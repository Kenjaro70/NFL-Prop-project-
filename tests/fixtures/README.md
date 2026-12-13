# Test fixtures

## `FAKE_odds.csv` — invented odds, NOT real data

Every line, price and book in this file was made up to exercise edge cases
in the SQL. Any CLV, ROI or calibration number computed from it is
**meaningless**. Every row has `source = FAKE`, and `src/pipeline.py` prints a
loud banner whenever it runs on a file with `FAKE` in its name.

Schema (one row per player-market line):

| column | type | meaning |
|---|---|---|
| source | VARCHAR | where the line came from (`FAKE` here) |
| odds_id | INTEGER | unique row id |
| book | VARCHAR | sportsbook |
| season, week | INTEGER | NFL season and regular-season week |
| player_name | VARCHAR | name as the book spells it |
| team | VARCHAR | team as the book spells it (any alias / full name) |
| market | VARCHAR | `pass_yds`, `rush_yds`, `rec_yds`, `receptions` |
| open_line, close_line | DOUBLE | the line at open and at close |
| open_over_price, open_under_price, close_over_price, close_under_price | INTEGER | American odds |

Lines are matched at player-WEEK grain (season, week, name+team key), and
labelled in this order: `bad_odds`, `unknown_market`, `postseason`,
`no_player`, `no_game`, `ambiguous_name`, `insufficient_history`, `matched`. Expected: matched 9, ambiguous_name 1,
no_player 1, no_game 1.

What each row tests:

| odds_id | purpose | expected match_status |
|---|---|---|
| 1 | "D.J. Moore" punctuation; line moves 70.5 -> 72.5 | matched |
| 2 | same player; same line, price moves | matched |
| 3 | override "Hollywood Brown" -> Marquise Brown; ARZ -> ARI; week 2 needs prior-season history | matched |
| 4 | traded player, now on KC | matched |
| 5 | whole-number line 5.0, actual 5 -> push; team given as "Kansas City Chiefs" | matched |
| 6 | override "Ken Walker" -> Kenneth Walker III | matched |
| 7 | same line, price move -> probability CLV | matched |
| 8 | JAC -> JAX | matched |
| 9 | pass_yds market (7 earlier residuals >= 5 needed for model_sd) | matched |
| 10 | two "Mike Williams" on LAC, both play 2023 week 3 | ambiguous_name |
| 11 | unknown player | no_player |
| 12 | Kelce has no game in week 7 (a prop on a player who doesn't play is void) | no_game |

## Why `make pipeline` on REAL stats shows different counts

`make pipeline` runs the same FAKE odds against the real nflverse stats, not
against the test stats fixture. The odds rows were written for the fixture's
invented world, so some of them don't hold in the real one. For example:

* row 4, "Hollywood Brown, KC, 2023": in reality Marquise Brown was on ARI in
  2023 and only joined KC in 2024 -> `no_player` on real data;
* row 10: only one Mike Williams played for LAC in 2023 -> `matched`;
* row 12: Kelce really did play 2023 week 7 -> `matched`.

So the tests' 9/1/1/1 is about the fixture; the real-data summary is expected
to differ, and neither set of CLV/ROI numbers means anything.

## Stats fixture

There is no stats file on disk. `tests/conftest.py::make_stats_frame()` builds a
small deterministic table with the real nflverse `player_stats` columns and the
tests write it to a temporary parquet file. See its docstring for the formulas
and the special cases (bye week, NaN stat, playoff game, kicker, trade, name
collision). The one playoff game (McCaffrey, 2023 week 19) is dropped from
`stg_player_week` and is the only row in `stg_postseason_weeks`.

## `FAKE_odds_snapshots.csv`: invented snapshots for the odds loader

Input for `scripts/load_odds.py` (one row per book, player, market, side and
snapshot time). Also invented. Each group of rows tests one loader rule:

| rows | player / market | rule | expected |
|---|---|---|---|
| 8 | D.J. Moore rec_yds | line moves 70.5 -> 71.5 -> 72.5; one pair after the 17:00Z kickoff | open 70.5, close 72.5; 2 rows `after_kickoff` |
| 8 | Travis Kelce "Receptions", sides "Over"/"Under" | alternate lines 4.5 and 6.5 beside the main 5.5 | open and close both 5.5 |
| 3 | Christian McCaffrey `player_rush_yds` | first snapshot has only an over | open is the first paired snapshot; 1 row `unpaired` |
| 4 | Patrick Mahomes pass_yds, sides `o`/`u` | two books | two output lines |
| 1 | Kelce `player_anytime_td` | market we don't model | `unknown_market` |
| 2 | D.J. Moore receptions | over price 0 | `invalid_price`; the under is left `unpaired` |
| 1 | Kelce rec_yds, side `yes` | unreadable side | `unknown_side` |

27 input rows in, 5 lines out. The report places every row exactly once:
2 `after_kickoff` + 1 `invalid_price` + 1 `unknown_market` + 1 `unknown_side`
+ 2 `unpaired` + 4 `alternate_line` + 16 `main_line` = 27. Run through the
pipeline with the stats fixture, all 5 lines are `matched`.

Harder cases (duplicates, conflicting prices, reordered or extra columns,
byte-order marks, naive timestamps, spelling changes between snapshots) are
built in `tests/test_adversarial_loader.py` with small CSVs written to a
temporary folder.
