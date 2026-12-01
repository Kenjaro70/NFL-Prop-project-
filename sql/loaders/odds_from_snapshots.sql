-- =============================================================================
-- loaders/odds_from_snapshots.sql
--
-- Turns raw sportsbook odds SNAPSHOTS into the odds table the pipeline reads
-- (the same columns as the FAKE odds fixture). Run by
-- scripts/load_odds.py, NOT by src/pipeline.py.
--
-- Builds:
--   odds_lines     one row per (book, season, week, player_name, team, market)
--                  with the opening and closing line and prices
--   loader_report  one row per reason a snapshot row was dropped, plus totals
--
-- Input:  raw_odds_snapshots  (view made by scripts/load_odds.py)
--   one row per (snapshot_time, book, player, market, SIDE):
--   book, season, week, player_name, team, market, side, line, price,
--   snapshot_time, commence_time (kickoff; NULL if the file has none)
--   plus source_label (the same text on every row)
-- =============================================================================


-- Same formula as american_to_prob in 03_market.sql. The loader runs in its
-- own DuckDB connection, so it needs its own copy of the macro.
CREATE OR REPLACE MACRO american_to_prob(price) AS
    CASE
        WHEN price > -100 AND price < 100 THEN NULL
        WHEN price < 0 THEN -price / (-price + 100.0)
        ELSE 100.0 / (price + 100.0)
    END;


-- -----------------------------------------------------------------------------
-- snapshot_rows: every input row, cleaned, with the reason it will be dropped
-- (NULL = keep). Keeping the dropped rows in one table makes the report honest:
-- every input row ends up counted exactly once.
-- -----------------------------------------------------------------------------
CREATE OR REPLACE TABLE snapshot_rows AS
WITH
-- Map the many spellings books and data vendors use onto our 4 markets.
-- Anything else (touchdowns, longest reception, ...) gets NULL.
named AS (
    SELECT
        *,
        CASE lower(trim(market))
            WHEN 'pass_yds'             THEN 'pass_yds'
            WHEN 'player_pass_yds'      THEN 'pass_yds'
            WHEN 'passing yards'        THEN 'pass_yds'
            WHEN 'rush_yds'             THEN 'rush_yds'
            WHEN 'player_rush_yds'      THEN 'rush_yds'
            WHEN 'rushing yards'        THEN 'rush_yds'
            WHEN 'rec_yds'              THEN 'rec_yds'
            WHEN 'player_reception_yds' THEN 'rec_yds'
            WHEN 'receiving yards'      THEN 'rec_yds'
            WHEN 'receptions'           THEN 'receptions'
            WHEN 'player_receptions'    THEN 'receptions'
        END AS market_std,
        CASE lower(trim(side))
            WHEN 'over'  THEN 'over'
            WHEN 'o'     THEN 'over'
            WHEN 'under' THEN 'under'
            WHEN 'u'     THEN 'under'
        END AS side_std
    FROM raw_odds_snapshots
)

SELECT
    *,
    -- First matching reason wins, like match_status in 03_market.sql.
    CASE
        WHEN market_std IS NULL                     THEN 'unknown_market'
        WHEN side_std IS NULL                       THEN 'unknown_side'
        WHEN line IS NULL OR price IS NULL          THEN 'missing_line_or_price'
        WHEN american_to_prob(price) IS NULL        THEN 'invalid_price'
        -- A snapshot taken after kickoff is a live (in-game) price, not a
        -- pre-game line. It must never become the "close".
        WHEN commence_time IS NOT NULL
         AND snapshot_time > commence_time          THEN 'after_kickoff'
    END AS drop_reason
FROM named;


-- -----------------------------------------------------------------------------
-- paired: one row per (line key, snapshot_time, line) that has exactly one
-- over AND exactly one under. A lone side can't be de-vigged, so it's unusable.
-- -----------------------------------------------------------------------------
CREATE OR REPLACE TABLE paired AS
SELECT
    book,
    season,
    week,
    player_name,
    team,
    market_std AS market,
    snapshot_time,
    line,
    any_value(price) FILTER (WHERE side_std = 'over')  AS over_price,
    any_value(price) FILTER (WHERE side_std = 'under') AS under_price
FROM snapshot_rows
WHERE drop_reason IS NULL
GROUP BY book, season, week, player_name, team, market_std, snapshot_time, line
HAVING count(*) FILTER (WHERE side_std = 'over')  = 1
   AND count(*) FILTER (WHERE side_std = 'under') = 1;


-- -----------------------------------------------------------------------------
-- odds_lines: the output. Grain: book, season, week, player_name, team, market.
-- -----------------------------------------------------------------------------
CREATE OR REPLACE TABLE odds_lines AS
WITH
-- Books often post ALTERNATE lines next to the main one (e.g. receptions 4.5
-- at -180 and 5.5 at -110 in the same snapshot). The main line is the one
-- priced closest to a coin flip, so keep the pair whose no-vig P(over) is
-- nearest 0.5. Ties go to the lower line, just so the choice is repeatable.
main_line AS (
    SELECT
        *,
        american_to_prob(over_price)
            / (american_to_prob(over_price) + american_to_prob(under_price)) AS nv_over
    FROM paired
    QUALIFY row_number() OVER (
        PARTITION BY book, season, week, player_name, team, market, snapshot_time
        ORDER BY abs(nv_over - 0.5), line
    ) = 1
),

-- Number each line's snapshots from the front (open) and from the back (close).
ordered AS (
    SELECT
        *,
        row_number() OVER line_history_asc  AS n_from_open,
        row_number() OVER line_history_desc AS n_from_close
    FROM main_line
    WINDOW
        line_history_asc AS (
            PARTITION BY book, season, week, player_name, team, market
            ORDER BY snapshot_time ASC
        ),
        line_history_desc AS (
            PARTITION BY book, season, week, player_name, team, market
            ORDER BY snapshot_time DESC
        )
),

-- One row per line: the first snapshot's numbers as "open", the last as "close".
-- A line seen only once has open = close.
open_close AS (
    SELECT
        book,
        season,
        week,
        player_name,
        team,
        market,
        any_value(line)        FILTER (WHERE n_from_open = 1)  AS open_line,
        any_value(over_price)  FILTER (WHERE n_from_open = 1)  AS open_over_price,
        any_value(under_price) FILTER (WHERE n_from_open = 1)  AS open_under_price,
        any_value(line)        FILTER (WHERE n_from_close = 1) AS close_line,
        any_value(over_price)  FILTER (WHERE n_from_close = 1) AS close_over_price,
        any_value(under_price) FILTER (WHERE n_from_close = 1) AS close_under_price
    FROM ordered
    GROUP BY book, season, week, player_name, team, market
)

SELECT
    (SELECT any_value(source_label) FROM raw_odds_snapshots) AS source,
    CAST(row_number() OVER (ORDER BY season, week, book, player_name, team, market)
         AS INTEGER) AS odds_id,
    book,
    CAST(season AS INTEGER) AS season,
    CAST(week AS INTEGER)   AS week,
    player_name,
    team,
    market,
    open_line,
    CAST(open_over_price   AS INTEGER) AS open_over_price,
    CAST(open_under_price  AS INTEGER) AS open_under_price,
    close_line,
    CAST(close_over_price  AS INTEGER) AS close_over_price,
    CAST(close_under_price AS INTEGER) AS close_under_price
FROM open_close
ORDER BY odds_id;


-- -----------------------------------------------------------------------------
-- loader_report: what happened to the input. 'unpaired' counts kept rows that
-- never formed an over/under pair at their snapshot and line.
-- -----------------------------------------------------------------------------
CREATE OR REPLACE TABLE loader_report AS
WITH
kept_rows AS (
    SELECT count(*) AS n FROM snapshot_rows WHERE drop_reason IS NULL
),
paired_rows AS (
    SELECT 2 * count(*) AS n FROM paired   -- each pair used 2 input rows
)
SELECT 'input_rows' AS item, count(*) AS n FROM snapshot_rows
UNION ALL
SELECT drop_reason, count(*) FROM snapshot_rows
WHERE drop_reason IS NOT NULL
GROUP BY drop_reason
UNION ALL
SELECT 'unpaired', (SELECT n FROM kept_rows) - (SELECT n FROM paired_rows)
UNION ALL
SELECT 'output_lines', count(*) FROM odds_lines;
