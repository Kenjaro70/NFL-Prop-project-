# Code review: NFL prop pipeline (main @ f888ecf)

A review of every file in the repository after PRs #1–#3. Each finding below
was reproduced on the real 2021–2024 nflverse data or the test fixtures, not
inferred from reading alone.

> **Status:** everything in this review except the modelling limitations is
> now fixed.
>
> - **S1, S2:** fixed in PR #4, the same PR that added this review. They have
>   11 new tests in `tests/test_odds_file.py`; 9 of them fail on the pre-fix
>   code, and the other 2 are guards that pass either way.
> - **N1–N5:** fixed in PR #5. See the status line under each nit.
> - **L1–L5:** the known modelling limitations are still open.

## Verdict

The pipeline is sound. Its core promises hold:

- **No leakage.** No feature or model probability uses the game it predicts,
  or any later game. This was checked by brute-force recomputation on all
  21,071 real player-weeks, and by mutation tests that change every stat in
  week *t* and confirm nothing at weeks ≤ *t* moves.
- **No fan-out.** Every join keeps its grain; pipeline checks fail the run if
  it doesn't.
- **No guessing.** An odds line that can't be tied to exactly one player who
  played that week is labelled and left out, never forced.

There were **2 should-fix issues**, both in how the pipeline read a
*hand-made* odds file (loader output was never affected). **Both are fixed in
PR #4.** The **5 nits** are fixed in PR #5. The **5 known modelling
limitations**, all documented already, are still open.

| Area | Grade | One-line reason |
|---|---|---|
| Correctness | Strong | Leakage and grain are enforced by checks and tests, not by convention. |
| Data handling | Strong | Loader and pipeline both read odds files by name; a bad cell labels one row instead of crashing (S1, S2 fixed). |
| Model | Basic, by design | Rolling average + pooled normal SD; fine as a baseline, not as an edge. |
| Tests | Strong, heavy | 185 offline tests, ~15 s; the two adversarial files carry much of the weight. |
| Readability | Strong | Every SQL table states its grain; CTEs are one idea each. |
| Operations | Good | `make data/odds/pipeline/test`; CI on 3.12 and 3.13. |

---

## How the code fits together

```
scripts/get_data.py ──▶ data/raw/player_stats_*.parquet ─┐
                                                          │  (view raw_player_stats)
scripts/load_odds.py ─▶ data/odds/odds.csv ───────────────┤  (view raw_odds)
  └ sql/loaders/odds_from_snapshots.sql                   ▼
                                    src/pipeline.py: UDFs → views → sql/01..04 → CHECKS
                                      01_staging   stg_player_week, player_name_xwalk
                                      02_features  player_features, player_projections
                                      03_market    stg_odds, market_lines
                                      04_eval      bet_results, clv_summary, calibration_buckets
```

`src/resolve.py` supplies the one identity rule used everywhere:
`build_key(name, team)` → `"djmoore|CHI"`. The pipeline registers it as a SQL
function so the stats side (01), the odds side (03) and the loader all build
keys the same way.

---

## Should fix

### S1. The pipeline reads the odds CSV by position, not by name

**Status: fixed in PR #4.** `create_raw_views` now reads every column as
text, picks the 14 columns by header name with `csv_header` (shared with the
loader) and converts them with `TRY_CAST`. A missing column or file stops the
run with a one-line error. An unreadable season, week, line or open price
makes that row `bad_odds`. A blank `odds_id` fails a new check,
`stg_odds_missing_odds_id`.

**Where:** `src/pipeline.py`, `create_raw_views`.
`read_csv(..., header = true, columns = {...})` applies the names and types
in the order listed and ignores the file's header.

**Evidence:**

- **Swapped columns.** `FAKE_odds.csv` with `team` and `player_name` swapped
  in the header loads without error. Every line then reads as player "CHI",
  team "D.J. Moore", and becomes `no_player`.
- **Extra column.** One extra column (`event_id`) crashes the run with
  `Error when sniffing file`.

**Why it matters:** this is the same bug the loader had in PR #2 and fixed in
PR #3. Loader output always has the right column order, so the normal path is
safe. But the README invites hand-made or vendor odds files, and a reordered
one fails silently.

**Fix:** do what `scripts/load_odds.py` does. Read with `all_varchar = true`,
select the 14 columns by name, and cast them in a `SELECT` (or `TRY_CAST`, so
a bad cell surfaces as `bad_odds`). Raise a clear error naming any missing
column. Add the two cases above as tests.

### S2. An unknown or oddly written market is labelled `insufficient_history`

**Status: fixed in PR #4.** `stg_odds` stores `lower(trim(market))`, and the
new status `unknown_market` comes right after `bad_odds`. It also catches a
blank market. That needs an explicit `market IS NULL`, because
`NULL NOT IN (...)` is NULL, not TRUE. A test pins the list to the markets
`02` builds.

**Where:** `sql/03_market.sql`. `stg_odds` keeps `market` exactly as written,
and `match_status` has no market check.

**Evidence:**

| Odds file `market` value | `player_id` | `match_status` |
|---|---|---|
| `longest_reception` | found | `insufficient_history` |
| `" REC_YDS "` (case and spaces) | found | `insufficient_history` |

The player is found, the projection join finds no such market, and the line
falls through to the "not enough games" label. Someone debugging would look in
the wrong place.

**Fix:**

1. In `stg_odds`, normalise with `lower(trim(market))`.
2. Add a status `unknown_market`, checked right after `bad_odds`:
   `WHEN market NOT IN ('pass_yds', 'rush_yds', 'rec_yds', 'receptions')`.
3. Add one test for each row of the table above.

---

## Known modelling limitations

These are design choices, already listed in `PLAN.md` §4 and the README. They
are repeated here because they decide how far any result can be trusted.

| # | Limitation | Effect | Way forward |
|---|---|---|---|
| L1 | nflverse omits most games where a player recorded no stat. | Lines on an active player who got zero targets fall out as `no_game` instead of losing. ROI and calibration lean toward overs. | A roster or snap-count source to say who was active. |
| L2 | One standard deviation per market, pooled over all players. | A star and a backup get the same spread, so probabilities are too confident for volatile players and too timid for steady ones. | Scale SD by the player's own volume, or model residuals per position. |
| L3 | Normal approximation for every market. | Receptions are small whole numbers, often 0–3 for backups; the normal curve fits poorly and ignores push probability on whole lines. | Poisson or negative binomial for receptions. |
| L4 | The rolling window crosses seasons. | Week 1 projections carry last season's role, even after a trade or a new starter. | Shrink early-season windows toward a positional prior, or decay old games. |
| L5 | Team-share totals count only recorded QB/RB/WR/TE rows. | Fullbacks are excluded (351 regular-season rows). Real-data coverage is 99.3% of targets and 99.6% of carries, so the effect is small. | Include FB rows in `team_week` only, not in `stg_player_week`. |

---

## Nits

| # | Where | Note |
|---|---|---|
| N1 | `src/resolve.py`, `OVERRIDES` comment | Says the canonical side must be "as nflverse spells it". Overrides are applied to both stats and odds, so direction doesn't matter; each pair just has to be the same person. All 7 pairs were checked against real data and are correct. Reword the comment so nobody "fixes" a correct entry. |
| N2 | `scripts/get_data.py` | A season file is cached forever. If you download a season while it's in progress, later weeks never arrive unless you pass `--force`. Say so in `--help`, or re-download the latest season by default. |
| N3 | `PLAN.md` | §2 is the original plan, partly superseded (§2.5 matching grain, §2.7 statuses), and §5 adds later work. A one-line note at the top saying "§2 is historical; the code and §5 are current" would prevent confusion during the rewrite drills. |
| N4 | `tests/test_adversarial.py`, `tests/test_adversarial_loader.py` | 1,150 lines, 63 tests, with their own copies of fixtures and helpers. They are the most valuable tests in the repo (they caught 15 real bugs). Moving the shared helpers (`write_odds`, `run_loader`, `assert_same`) into `conftest.py` would roughly halve them. |
| N5 | `sql/03_market.sql`, `no_game` | An odds row for a playoff week (19+) also becomes `no_game`, because staging keeps regular season only. Correct, but a `postseason` label would explain it. |

**Status: all five fixed in PR #5.**

- **N1:** the comment now says what is true. The map is applied to both
  sides of every join, so direction doesn't matter and the value needn't be
  the nflverse spelling. That is the case for 2 of the 7 entries: nflverse
  writes "Josh Palmer" and "Chig Okonkwo". A new test flips every pair and
  checks each alias still meets its name.
- **N2:** `get_data.py` downloads a season again when its cached copy was
  saved before the season ended (March 1 of the next year, by the file's
  modification time). A copy saved after that is reused. There are 4 new
  tests, and the real 2021–2024 files stay cached.
- **N3:** `PLAN.md` opens with how to read it. Each §2 section that changed
  ends with a "Since then" line pointing to §5, and the practice guide's
  drill table now lists the §5 sections for each drill.
- **N4:** this finding overstated the gain. Shared helpers and constants moved
  to `tests/helpers.py`: CSV reading and writing, loading a script, the odds
  header, feature columns, the stats parquet, and running the pipeline. That
  gives each one a single source of truth, but the two adversarial files only
  shrank from 1,154 to 1,098 lines, about 5%, not half. Most of their length
  is test bodies, which are explicit on purpose. All 177 existing tests kept
  the same names and still pass, and re-applying four earlier deliberate
  breaks shows they still catch the same bugs.
- **N5:** a new staging table, `stg_postseason_weeks`, plus a `postseason`
  status after `unknown_market`. The weeks come from the data, not a
  hard-coded number, because "19+" only holds from 2021: in 2020 the
  playoffs were weeks 18–21. A new check, `postseason_week_overlap`, fails the
  run if a week is both regular season and playoffs.

---

## File by file

### Python

**`src/resolve.py`**
- **Good:** small, pure functions; Unicode accents handled with NFKD; suffixes
  only stripped from the end; unknown teams return `None` instead of a guess;
  `report_unmatched` suggests the closest key. 41 tests.
- **Watch:** nothing open (N1 fixed in PR #5).

**`src/pipeline.py`**
- **Good:**
  - It is the only place that knows file paths.
  - UDFs are registered with `null_handling="special"`, which DuckDB 2.x needs.
  - Every check is a "must return 0" query, and all failures are reported together.
  - The connection is closed when a run fails.
  - The FAKE banner checks both the file name and the `source` column.
- **Watch:** nothing open (S1 fixed in PR #4).

**`scripts/get_data.py`**
- **Good:** downloads to `.part`, verifies the parquet, then renames, so an
  interrupted download never leaves a broken file. A season saved before it
  ended is downloaded again. The tests mock the network.
- **Watch:** nothing open (N2 fixed in PR #5).

**`scripts/load_odds.py`**
- **Good:**
  - Columns are read by name.
  - Everything is read as text and converted in SQL, so one bad cell drops one row.
  - Times without an offset are UTC on every machine.
  - Bad input gives a one-line error, not a traceback.
  - It refuses to write output if the report doesn't add up.
- **Watch:** nothing open.

**`scripts/q.py`**
- **Good:** opens the database read-only, so practice queries can't damage it.

### SQL

**`01_staging.sql`**
- **Good:**
  - Grain stated for both tables.
  - No hidden dedupe, so duplicates fail loudly instead.
  - `coalesce` to 0 before averaging.
  - `week_index` gives one sort key across seasons.
- **Watch:** `player_name_xwalk.is_ambiguous` is season-level and descriptive
  only. The comment says so, which matters because matching uses week-level
  ambiguity.

**`02_features.sql`**
- **Good:**
  - The `last6` window ends at `1 PRECEDING`.
  - `ROWS` counts games, not weeks.
  - `model_sd` uses `RANGE` on `week_index`, so other players' same-week games
    can't leak in.
  - The share join is a `LEFT JOIN`, so unknown teams keep their rows.
  - Every one of these choices is commented with its reason.
- **Watch:** L2–L5.

**`03_market.sql`**
- **Good:**
  - Matching at player-week grain enforces the team at game time and makes
    ambiguity a per-week question.
  - Only LEFT JOINs to unique right-hand sides, so nothing fans out.
  - `match_status` checks run in a clear order.
  - Invalid American prices give NULL.
- **Watch:** nothing open (S2 fixed in PR #4, N5 in PR #5).

**`04_eval.sql`**
- **Good:**
  - Side-relative columns remove over/under branching.
  - `clv_prob` only exists when the line didn't move.
  - A push is only an exact tie.
  - Both ROI conventions are shown.
  - `pct_beat_close` ignores unknown closes instead of counting them as losses.
- **Watch:** with fake odds, every number here is meaningless (the banner says so).

**`loaders/odds_from_snapshots.sql`**
- **Good:**
  - Two-stage drop reasons: row checks first, neighbour checks only on rows
    that passed.
  - Duplicates are separated from conflicts.
  - The main-line tie-break is deterministic.
  - The report places every input row exactly once.
- **Watch:** the main-line rule (nearest to 50%) is a heuristic and is
  commented as one.

### Tests and tooling

**Coverage by file:**

| Test file | Tests |
|---|---|
| `test_resolve.py` | 41 |
| `test_adversarial.py` | 32 |
| `test_adversarial_loader.py` | 31 |
| `test_load_odds.py` | 17 |
| `test_market_eval.py` | 15 |
| `test_features_leakage.py` | 13 |
| `test_pipeline_contract.py` | 7 |
| `test_staging.py` | 9 |
| `test_get_data.py` | 9 |
| `test_odds_file.py` (S1, S2) | 11 |
| **Total** | **185** (≈15 s, all offline) |

**What the tests prove:**
- Leakage is tested by mutation, not just by example.
- Grain and row counts are asserted at every join.
- Each fixture row exists for one stated reason, documented in
  `tests/fixtures/README.md`.
- 15 deliberate one-line breaks to the SQL were applied during development
  and review, and all but one were caught. The exception is `04`'s `ELSE 'push'`, which
  earlier stages make unreachable; it is explained in the practice guide.

**Tooling:**
- **CI:** `.github/workflows/tests.yml` runs `make test` on Python 3.12 and
  3.13 for every PR and push to `main`.
- **Dependencies:** `duckdb` is pinned to `>=2.0,<3`. pandas and pyarrow are
  only needed by the tests.

---

## Recommended next steps, in order

1. ~~**S1:** read the pipeline's odds file by name.~~ Done in PR #4.
2. ~~**S2:** normalise `market` and add `unknown_market`.~~ Done in PR #4.
3. ~~**N1–N5:** the five nits.~~ Done in PR #5.
4. **Real odds:** get historical snapshots and run `make odds` and
   `make pipeline ODDS=...`. Until then CLV, ROI and calibration are
   placeholders.
5. **L1:** add an active-player source before trusting ROI or calibration on
   real odds.
6. **L2, L3:** a better spread and a count model for receptions. That's the
   first real modelling work.
