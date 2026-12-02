# NFL-Prop-project-

Backtest player-prop lines (passing / rushing / receiving yards, receptions)
against a simple rolling-average model, using DuckDB SQL over nflverse weekly
player stats.

> **Warning:** the only odds in this repo are invented test fixtures
> (`tests/fixtures/FAKE_odds*.csv`). Until you load real odds (see below), every
> CLV / ROI / calibration number the pipeline prints is **meaningless**, and the
> pipeline prints a FAKE banner to remind you.

## Quickstart

```bash
pip install -r requirements.txt
make data       # download nflverse player_stats 2021-2024 into data/raw/
make pipeline   # build data/nfl.duckdb and print a summary
make test       # offline tests (no network, no data/ needed)
```

`make data SEASONS="2023 2024"` downloads only some seasons. Files already in
`data/raw/` are reused, except a season saved before it ended: that one is
downloaded again, so running `make data` during a season picks up new weeks.

### Real odds

Odds usually arrive as snapshots: one row per book, player, market, side and
time. `scripts/load_odds.py` turns those into the odds file the pipeline reads:

```bash
make odds SNAPSHOTS=path/to/snapshots.csv     # writes data/odds/odds.csv
make pipeline ODDS=data/odds/odds.csv
```

Snapshot columns, matched by name in any order (extra columns are ignored):
`book, season, week, player_name, team, market, side, line, price,
snapshot_time` and optionally `commence_time` (kickoff). Times without a
timezone offset are read as UTC.

The loader:
* groups snapshots into props on the same name+team key the pipeline uses, so
  "KC" and "Kansas City Chiefs" (or "D.J." and "DJ") stay one prop;
* drops unusable rows with a reason: missing key fields, unknown market or
  side, missing or invalid price, after kickoff, exact duplicates, and
  conflicting prices for the same side at the same moment;
* pairs each over with its under, keeps the main line when a book also posts
  alternates, and takes the first and last pair as the open and close;
* prints where every input row went, and refuses to write if the numbers don't
  add up.

See the docstring in `scripts/load_odds.py` for the accepted spellings.

The pipeline reads any odds file, loader output or hand-made, by column name:
order doesn't matter and extra columns are ignored. A missing column stops the
run with a one-line error. An unreadable cell labels that one line `bad_odds`,
a market the model doesn't project is labelled `unknown_market`, and a line
for a playoff week is labelled `postseason` (the model is regular season only).

Query the result with `python3 scripts/q.py "SELECT ..."` (or the `duckdb`
CLI if you have it); all outputs are plain tables.

**Learning the code?** Start with [docs/PRACTICE.md](docs/PRACTICE.md): a guided
tour, exercises with hidden answers, spot-the-bug drills and rewrite drills
graded by the test suite. `docs/practice.html` is the same guide as a page with
click-to-reveal answers and progress tracking; download it and open it in a
browser.

## Layout

| path | what |
|---|---|
| `scripts/get_data.py` | downloads `player_stats_{season}.parquet` from the nflverse release |
| `scripts/load_odds.py` | runs `sql/loaders/odds_from_snapshots.sql`: odds snapshots -> odds file |
| `scripts/q.py` | runs a read-only query against `data/nfl.duckdb` |
| `src/resolve.py` | name/team normalization and join keys |
| `src/pipeline.py` | registers UDFs, creates the raw views, runs `sql/NN_*.sql` in order, runs checks |
| `sql/01_staging.sql` | `stg_player_week`, `player_name_xwalk`, `stg_postseason_weeks` |
| `sql/02_features.sql` | `player_features`, `player_projections` |
| `sql/03_market.sql` | `stg_odds`, `market_lines` |
| `sql/04_eval.sql` | `bet_results`, `clv_summary`, `calibration_buckets` |
| `sql/loaders/odds_from_snapshots.sql` | pairing, kickoff filter, main line, open/close |
| `.github/workflows/tests.yml` | runs `make test` on every pull request |
| `docs/PRACTICE.md`, `docs/practice.html` | study guide (the HTML version has click-to-reveal answers) |
| `docs/CODE_REVIEW.md` | review of the whole codebase: verdict, open issues, limitations, next steps |

## Table lineage

```
raw_player_stats (view: parquet)          raw_odds (view: csv)
   |                                          |
   +--> stg_player_week --> player_features   |
   |         |                  |             |
   |         v                  v             v
   |    player_name_xwalk   player_projections  stg_odds
   |         \                  |              /
   |          +-----------> market_lines <----+
   |                             |
   |                             v
   |                        bet_results
   |                        /         \
   |                 clv_summary   calibration_buckets
```

Linear form: `raw_player_stats -> stg_player_week / player_name_xwalk /
stg_postseason_weeks ->
player_features -> player_projections -> stg_odds -> market_lines ->
bet_results -> clv_summary / calibration_buckets`.

## Known risks

* **Evaluation set is selected on outcome.** nflverse weekly stats omit most
  games where a player recorded nothing. Lines are matched at player-week
  grain, so a line on a player who was active but had zero stats falls out as
  `no_game` instead of being graded (it would almost always be an under). This
  biases ROI and calibration toward overs. The fix is a roster / snap-count
  source that says who was active.
* The odds in the repo are FAKE (see the warning above).
* **Team shares only count recorded skill players.** `avg_target_share_l6` and
  `avg_carry_share_l6` divide by the team total of QB/RB/WR/TE rows in
  nflverse, which is close to, but not exactly, the team's true total.
* See `PLAN.md` section 4 for the full list.

## Model in one paragraph

A player's projection for a stat is the average of that stat over the
player's last 6 regular-season games (crossing season boundaries, never including the game
itself), once the player has at least 3. The spread is the standard deviation of past
projection errors for that market across all players, using only earlier
weeks. `player_features` also carries last-6 averages of target share and
carry share; they are features only and not yet used in a projection. A line
is matched to the player who played that week under that
name and team (team at game time; no game that week -> void, `no_game`).
P(over) at the opening line comes from a normal approximation; the bet
side is whichever side the model likes more than the no-vig market price.
