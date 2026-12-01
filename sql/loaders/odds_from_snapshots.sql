-- =============================================================================
-- loaders/odds_from_snapshots.sql
--
-- Turns raw sportsbook odds SNAPSHOTS into the odds table the pipeline reads
-- (the same columns as the FAKE odds fixture). Run by scripts/load_odds.py,
-- NOT by src/pipeline.py.
--
-- Builds:
--   snapshot_rows  every input row, typed, with drop_reason (NULL = kept)
--   paired         one row per (prop, snapshot_time, line) with both sides
--   odds_lines     THE OUTPUT: one row per prop = (book, season, week,
--                  player key, market), with opening and closing line/prices
--   loader_report  where every input row went; the items add up to input_rows
--
-- Input:  raw_odds_snapshots  (view made by scripts/load_odds.py)
--   every column arrives as TEXT, exactly as written in the file:
--   book, season, week, player_name, team, market, side, line, price,
--   snapshot_time, commence_time (NULL if the file has none), source_label.
--   Times without an offset are read as UTC (load_odds.py sets TimeZone).
-- UDFs:   build_key  (Python, src/resolve.py; registered by load_odds.py)
--
-- Why one PLAYER KEY instead of the raw name and team: vendors spell the same
-- prop differently across snapshots ("KC" then "Kansas City Chiefs", "D.J.
-- Moore" then "DJ Moore"). Grouping on the raw text would split one prop into
-- two lines and the pipeline would grade the same bet twice. build_key gives
-- the same key the pipeline joins on, so spellings collapse into one prop.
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
-- snapshot_rows
-- Grain: one row per INPUT row. Every row ends up with at most one
-- drop_reason, so the report can account for each one exactly once.
-- -----------------------------------------------------------------------------
CREATE OR REPLACE TABLE snapshot_rows AS
WITH
-- Text -> types. TRY_CAST gives NULL instead of crashing on a bad value, so
-- one unreadable cell drops one row (with a reason) instead of the whole file.
typed AS (
    SELECT
        nullif(trim(book), '')                         AS book,
        TRY_CAST(trim(season) AS INTEGER)              AS season,
        TRY_CAST(trim(week) AS INTEGER)                AS week,
        nullif(trim(player_name), '')                  AS player_name,
        nullif(trim(team), '')                         AS team,
        market,
        side,
        TRY_CAST(trim(line) AS DOUBLE)                 AS line,
        nullif(trim(price), '')                        AS price_text,
        -- "EVEN"/"EV" is how some books write +100. Read the rest as a number
        -- first so "+125" and "-110.0" both work, then round to whole odds.
        CASE
            WHEN upper(trim(price)) IN ('EVEN', 'EV') THEN 100
            ELSE CAST(round(TRY_CAST(trim(price) AS DOUBLE)) AS INTEGER)
        END                                            AS price,
        TRY_CAST(trim(snapshot_time) AS TIMESTAMPTZ)   AS snapshot_time,
        TRY_CAST(trim(commence_time) AS TIMESTAMPTZ)   AS commence_time,
        source_label
    FROM raw_odds_snapshots
),

-- Map the many spellings books and vendors use onto our 4 markets, and
-- attach the player key. Anything else (touchdowns, longest reception, ...)
-- gets a NULL market.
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
        END AS side_std,
        build_key(player_name, team) AS player_key,
        -- Kickoff for the player's game, taken from ANY row that has it, so a
        -- row with a blank commence_time can't slip past the kickoff filter.
        max(commence_time) OVER (
            PARTITION BY season, week, build_key(player_name, team)
        ) AS kickoff
    FROM typed
),

-- Stage 1: reasons that only need the row itself (first match wins).
row_checks AS (
    SELECT
        *,
        CASE
            WHEN book IS NULL OR season IS NULL OR week IS NULL
              OR player_name IS NULL OR snapshot_time IS NULL THEN 'missing_key'
            WHEN market_std IS NULL                           THEN 'unknown_market'
            WHEN side_std IS NULL                             THEN 'unknown_side'
            WHEN line IS NULL OR price_text IS NULL           THEN 'missing_line_or_price'
            WHEN american_to_prob(price) IS NULL              THEN 'invalid_price'
            -- After kickoff it's a live (in-game) price, not a pre-game line.
            -- It must never become the "close".
            WHEN kickoff IS NOT NULL AND snapshot_time > kickoff THEN 'after_kickoff'
        END AS row_reason
    FROM named
),

-- Stage 2: reasons that compare a row with its neighbours. Only rows that
-- passed stage 1 take part, so a junk row can't create a false conflict.
-- "One side of one line at one moment" = book, season, week, player_key,
-- market, side, line, snapshot_time.
neighbour_checks AS (
    SELECT
        *,
        CASE
            -- the vendor sent two DIFFERENT prices for the same side, line
            -- and moment: we can't tell which is right, so drop them all
            WHEN min(price) OVER one_side <> max(price) OVER one_side THEN 'conflicting_price'
            -- an exact repeat (same price): keep the first copy, drop the rest
            WHEN row_number() OVER (one_side ORDER BY price) > 1       THEN 'duplicate'
        END AS neighbour_reason
    FROM row_checks
    WHERE row_reason IS NULL
    WINDOW one_side AS (
        PARTITION BY book, season, week, player_key, market_std, side_std, line, snapshot_time
    )
)

SELECT * EXCLUDE (row_reason), row_reason AS drop_reason
FROM row_checks
WHERE row_reason IS NOT NULL

UNION ALL

SELECT * EXCLUDE (row_reason, neighbour_reason), neighbour_reason AS drop_reason
FROM neighbour_checks;


-- -----------------------------------------------------------------------------
-- paired
-- Grain: prop + snapshot_time + line, only where BOTH an over and an under
-- survived. After stage 2 each side has at most one row here, so "both sides"
-- just means "two rows". A lone side can't be de-vigged, so it's unusable.
-- -----------------------------------------------------------------------------
CREATE OR REPLACE TABLE paired AS
SELECT
    book,
    season,
    week,
    player_key,
    market_std AS market,
    snapshot_time,
    line,
    any_value(player_name)                                AS player_name,
    any_value(team)                                       AS team,
    any_value(source_label)                               AS source_label,
    any_value(price) FILTER (WHERE side_std = 'over')     AS over_price,
    any_value(price) FILTER (WHERE side_std = 'under')    AS under_price
FROM snapshot_rows
WHERE drop_reason IS NULL
GROUP BY book, season, week, player_key, market_std, snapshot_time, line
HAVING count(*) FILTER (WHERE side_std = 'over')  = 1
   AND count(*) FILTER (WHERE side_std = 'under') = 1;


-- -----------------------------------------------------------------------------
-- main_lines
-- Grain: prop + snapshot_time. Books often post ALTERNATE lines beside the main
-- one (e.g. receptions 4.5 at -180 and 5.5 at -110 in the same snapshot). We
-- assume the main line is the pair priced closest to a coin flip: no-vig
-- P(over) nearest 0.5. That is a heuristic. If a book re-prices so an
-- alternate becomes the closest, the "line" appears to move a point; 04's CLV
-- logic handles different open and close lines (it uses line points then).
-- The distance is rounded so mirror-image prices (-130/+110 vs +110/-130) tie
-- exactly despite floating-point noise; ties go to the lower line.
-- -----------------------------------------------------------------------------
CREATE OR REPLACE TABLE main_lines AS
SELECT *
FROM (
    SELECT
        *,
        american_to_prob(over_price)
            / (american_to_prob(over_price) + american_to_prob(under_price)) AS nv_over
    FROM paired
)
QUALIFY row_number() OVER (
    PARTITION BY book, season, week, player_key, market, snapshot_time
    ORDER BY round(abs(nv_over - 0.5), 9), line
) = 1;


-- -----------------------------------------------------------------------------
-- odds_lines: THE OUTPUT. Grain: book, season, week, player_key, market.
-- Open = the prop's first snapshot, close = its last. A prop seen once has
-- open = close. player_name and team are written as they appeared in the
-- LAST snapshot; the pipeline rebuilds the same key from them.
-- -----------------------------------------------------------------------------
CREATE OR REPLACE TABLE odds_lines AS
WITH
-- Number each prop's snapshots from the front (open) and from the back (close).
ordered AS (
    SELECT
        *,
        row_number() OVER (prop_history ORDER BY snapshot_time ASC)  AS n_from_open,
        row_number() OVER (prop_history ORDER BY snapshot_time DESC) AS n_from_close
    FROM main_lines
    WINDOW prop_history AS (PARTITION BY book, season, week, player_key, market)
),

-- One row per prop: the first snapshot's numbers as "open", the last as "close".
open_close AS (
    SELECT
        book,
        season,
        week,
        player_key,
        market,
        any_value(source_label)                                AS source,
        arg_max(player_name, snapshot_time)                    AS player_name,
        arg_max(team, snapshot_time)                           AS team,
        any_value(line)        FILTER (WHERE n_from_open = 1)  AS open_line,
        any_value(over_price)  FILTER (WHERE n_from_open = 1)  AS open_over_price,
        any_value(under_price) FILTER (WHERE n_from_open = 1)  AS open_under_price,
        any_value(line)        FILTER (WHERE n_from_close = 1) AS close_line,
        any_value(over_price)  FILTER (WHERE n_from_close = 1) AS close_over_price,
        any_value(under_price) FILTER (WHERE n_from_close = 1) AS close_under_price
    FROM ordered
    GROUP BY book, season, week, player_key, market
)

SELECT
    source,
    CAST(row_number() OVER (ORDER BY season, week, book, player_key, market)
         AS INTEGER) AS odds_id,
    book,
    season,
    week,
    player_name,
    team,
    market,
    open_line,
    open_over_price,
    open_under_price,
    close_line,
    close_over_price,
    close_under_price
FROM open_close
ORDER BY odds_id;


-- -----------------------------------------------------------------------------
-- loader_report: where every input row went. Each row lands in exactly one item:
--   <drop reason>   dropped in snapshot_rows
--   unpaired        kept, but its other side never showed up
--   alternate_line  part of a pair that lost the main-line choice
--   main_line       part of a pair used as a main line (open, close or between)
-- so input_rows = drop reasons + unpaired + alternate_line + main_line.
-- load_odds.py checks that identity and refuses to write if it breaks.
-- -----------------------------------------------------------------------------
CREATE OR REPLACE TABLE loader_report AS
WITH
counts AS (
    SELECT
        (SELECT count(*) FROM snapshot_rows WHERE drop_reason IS NULL) AS kept_rows,
        (SELECT 2 * count(*) FROM paired)                              AS paired_rows,
        (SELECT 2 * count(*) FROM main_lines)                          AS main_rows
)
SELECT 'input_rows' AS item, count(*) AS n FROM snapshot_rows
UNION ALL
SELECT drop_reason, count(*) FROM snapshot_rows
WHERE drop_reason IS NOT NULL
GROUP BY drop_reason
UNION ALL
SELECT 'unpaired', kept_rows - paired_rows FROM counts
UNION ALL
SELECT 'alternate_line', paired_rows - main_rows FROM counts
UNION ALL
SELECT 'main_line', main_rows FROM counts
UNION ALL
SELECT 'output_lines', count(*) FROM odds_lines;
