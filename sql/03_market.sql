-- =============================================================================
-- 03_market.sql
--
-- Builds:
--   stg_odds      one row per odds CSV row (odds_id)
--                 typed odds + resolution key + no-vig probabilities
--   market_lines  exactly one row per stg_odds row (odds_id)
--                 each line joined to its player and projection, with a
--                 match_status and the model's P(over)
--
-- Inputs: raw_odds            (view over the odds CSV, made by src/pipeline.py)
--         stg_player_week     (01_staging.sql)  who played which week
--         player_name_xwalk   (01_staging.sql)  which keys exist each season
--         stg_postseason_weeks (01_staging.sql) which weeks are playoffs
--         player_projections  (02_features.sql)
-- UDFs:   normalize_team, build_key, normal_cdf  (Python, src/pipeline.py)
-- =============================================================================


-- -----------------------------------------------------------------------------
-- Macros (SQL-only helper functions).
--
-- american_to_prob: implied probability of an American price, vig included.
--   -110 -> 110/210 = 0.5238    +150 -> 100/250 = 0.40    +100 -> 0.50
-- american_profit: profit on a winning 1-unit stake.
--   -110 -> 100/110 = 0.909     +150 -> 1.50
--
-- Both return NULL for a price strictly between -100 and +100 (e.g. 0, -50,
-- 75). American odds never live there: a price is either >= +100 (underdog)
-- or <= -100 (favourite). Such a value is a data error, and the formulas would
-- otherwise produce nonsense (price 0 -> "probability" 1.0, profit 1/0).
-- A NULL price stays NULL, and market_lines labels the row 'bad_odds'.
-- -----------------------------------------------------------------------------
CREATE OR REPLACE MACRO american_to_prob(price) AS
    CASE
        WHEN price > -100 AND price < 100 THEN NULL
        WHEN price < 0 THEN -price / (-price + 100.0)
        ELSE 100.0 / (price + 100.0)
    END;

CREATE OR REPLACE MACRO american_profit(price) AS
    CASE
        WHEN price > -100 AND price < 100 THEN NULL
        WHEN price > 0 THEN price / 100.0
        ELSE 100.0 / -price
    END;


-- -----------------------------------------------------------------------------
-- stg_odds
-- Grain: odds_id (one row per CSV row)
--
-- No-vig ("fair") probability: the book's two implied probabilities add up to
-- more than 1 (that extra is the vig). Dividing each by their sum removes it:
--   nv_over = imp_over / (imp_over + imp_under)
-- Done for both the open and the close.
-- -----------------------------------------------------------------------------
CREATE OR REPLACE TABLE stg_odds AS
WITH
-- Keep the raw columns, but rename the book's team spelling to team_raw and
-- add the canonical team + the join key (same build_key as the stats side).
-- The market is written the way 02_features.sql writes it: lowercase, no
-- surrounding spaces, so " REC_YDS " and "rec_yds" are the same market.
keyed AS (
    SELECT
        raw_odds.* RENAME (team AS team_raw, market AS market_raw),
        normalize_team(raw_odds.team)                  AS team,
        build_key(raw_odds.player_name, raw_odds.team) AS join_key,
        lower(trim(raw_odds.market))                   AS market
    FROM raw_odds
),

-- Implied probabilities straight from the prices (still include the vig).
implied AS (
    SELECT
        *,
        american_to_prob(open_over_price)   AS imp_open_over,
        american_to_prob(open_under_price)  AS imp_open_under,
        american_to_prob(close_over_price)  AS imp_close_over,
        american_to_prob(close_under_price) AS imp_close_under
    FROM keyed
),

-- Remove the vig by normalising each pair to sum to 1.
no_vig AS (
    SELECT
        *,
        imp_open_over   / (imp_open_over  + imp_open_under)  AS nv_open_over,
        imp_open_under  / (imp_open_over  + imp_open_under)  AS nv_open_under,
        imp_close_over  / (imp_close_over + imp_close_under) AS nv_close_over,
        imp_close_under / (imp_close_over + imp_close_under) AS nv_close_under
    FROM implied
)

SELECT
    odds_id,
    source,
    book,
    season,
    week,
    player_name,
    team_raw,
    team,
    join_key,
    market,
    open_line,
    open_over_price,
    open_under_price,
    close_line,
    close_over_price,
    close_under_price,
    imp_open_over,
    imp_open_under,
    imp_close_over,
    imp_close_under,
    nv_open_over,
    nv_open_under,
    nv_close_over,
    nv_close_under
FROM no_vig
ORDER BY odds_id;


-- -----------------------------------------------------------------------------
-- market_lines
-- Grain: odds_id - EXACTLY one row per stg_odds row.
--
-- Matching happens at PLAYER-WEEK grain: an odds row (season, week, join_key)
-- is resolved against the stg_player_week rows of THAT SAME week. That means
--   * the team must be the player's team AT GAME TIME. A stale team on the
--     line ("McCaffrey, SF" in a week McCaffrey played for CAR) does not match;
--   * "ambiguous" means >1 different players with that join_key played in
--     that same week. A namesake who joins the team later cannot change how
--     an earlier line was matched (that would be leakage through identity).
-- This mirrors the sportsbook rule: a prop on a player who doesn't play is
-- void. So a line with no game that week is never graded.
--
-- Only LEFT JOINs, and every right-hand side is unique on its join columns,
-- so a line can never be duplicated ("fan out") or dropped. Lines that cannot
-- be used are kept and labelled by match_status, checked IN THIS ORDER:
--   'bad_odds'             the row itself is unusable: season, week or
--                          open_line missing/unreadable, or an open price
--                          missing/invalid
--   'unknown_market'       not one of the four markets 02_features.sql
--                          projects (or blank), so it can never get a projection
--   'postseason'           a playoff week; the model is regular season only
--                          (only weeks with playoff rows in the stats are known)
--   'no_player'            join_key never seen in that season, or the team is
--                          unknown ('|?' keys never match, even each other)
--   'no_game'              key known that season, but no game that week
--                          (bye, inactive, traded away, or stale team)
--   'ambiguous_name'       >1 player with this key played that week -> never guess
--   'insufficient_history' player played, but no projection or model_sd yet
--   'matched'              usable
--
-- p_over_model is evaluated at the OPEN line, because the bet is assumed to be
-- placed at the open:
--   P(actual > line) = 1 - Phi((open_line - projection) / model_sd)
-- -----------------------------------------------------------------------------
CREATE OR REPLACE TABLE market_lines AS
WITH
-- Every key that exists in each season (any week). Only used to tell
-- 'no_player' (never heard of him) apart from 'no_game' (known, didn't play).
season_keys AS (
    SELECT DISTINCT
        season,
        join_key
    FROM player_name_xwalk
),

-- Who played in each week under each key. Unique on (season, week, join_key),
-- so joining it to the odds cannot fan out.
week_keys AS (
    SELECT
        season,
        week,
        join_key,
        count(DISTINCT player_id) AS n_players,
        min(player_id)            AS any_player_id
    FROM stg_player_week
    GROUP BY season, week, join_key
),

-- Attach the season-level and week-level lookups to each line.
-- Keys ending in '|?' (team unknown) are excluded from both lookups:
-- "unknown" is not a team, so two unknowns must never match each other.
odds_player AS (
    SELECT
        o.*,
        sk.join_key IS NOT NULL AS key_in_season,
        pw.week IS NOT NULL      AS is_postseason,
        wk.n_players,
        -- a player_id only when exactly one player owns the key that week
        CASE WHEN wk.n_players = 1 THEN wk.any_player_id END AS player_id
    FROM stg_odds AS o
    LEFT JOIN season_keys AS sk
           ON sk.season   = o.season
          AND sk.join_key = o.join_key
          AND o.join_key NOT LIKE '%|?'
    LEFT JOIN week_keys AS wk
           ON wk.season   = o.season
          AND wk.week     = o.week
          AND wk.join_key = o.join_key
          AND o.join_key NOT LIKE '%|?'
    -- unique on (season, week), so this can't fan out either
    LEFT JOIN stg_postseason_weeks AS pw
           ON pw.season = o.season
          AND pw.week   = o.week
),

-- Attach the projection for that player, week and market.
-- player_projections is unique on (player_id, season, week, market).
odds_proj AS (
    SELECT
        op.*,
        pp.projection,
        pp.model_sd,
        pp.n_prior_games,
        pp.actual
    FROM odds_player AS op
    LEFT JOIN player_projections AS pp
           ON pp.player_id = op.player_id
          AND pp.season    = op.season
          AND pp.week      = op.week
          AND pp.market    = op.market
),

-- Label each line (first matching rule wins) and compute the model probability.
labelled AS (
    SELECT
        *,
        CASE
            -- imp_open_* is NULL when the price is NULL or not a valid American
            -- price. season/week are NULL when the cell was blank or unreadable.
            WHEN season IS NULL
              OR week IS NULL
              OR open_line IS NULL
              OR imp_open_over IS NULL
              OR imp_open_under IS NULL  THEN 'bad_odds'
            -- Must list exactly the markets built in 02_features.sql
            -- (a test checks that). "market IS NULL" is needed because
            -- NULL NOT IN (...) is NULL, not TRUE, and would slip through.
            WHEN market IS NULL
              OR market NOT IN ('pass_yds', 'rush_yds', 'rec_yds', 'receptions')
                                         THEN 'unknown_market'
            WHEN is_postseason           THEN 'postseason'
            WHEN NOT key_in_season       THEN 'no_player'
            WHEN n_players IS NULL       THEN 'no_game'
            WHEN n_players > 1           THEN 'ambiguous_name'
            -- model_sd = 0 would divide by zero below; treat it as unusable
            WHEN projection IS NULL
              OR model_sd IS NULL
              OR model_sd = 0            THEN 'insufficient_history'
            ELSE 'matched'
        END AS match_status,
        1 - normal_cdf((open_line - projection) / nullif(model_sd, 0)) AS p_over_model
    FROM odds_proj
)

SELECT
    odds_id,
    match_status,
    source,
    book,
    season,
    week,
    player_name,
    team_raw,
    team,
    join_key,
    player_id,
    market,
    open_line,
    open_over_price,
    open_under_price,
    close_line,
    close_over_price,
    close_under_price,
    nv_open_over,
    nv_open_under,
    nv_close_over,
    nv_close_under,
    projection,
    model_sd,
    n_prior_games,
    actual,
    p_over_model
FROM labelled
ORDER BY odds_id;
