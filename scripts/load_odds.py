"""Convert sportsbook odds snapshots into the odds CSV the pipeline reads.

    python3 scripts/load_odds.py snapshots.csv --out data/odds/odds.csv
    make pipeline ODDS=data/odds/odds.csv

Input: a CSV with one row per (snapshot, book, player, market, side).
Columns are matched by NAME, in any order; extra columns are ignored.

    required: book, season, week, player_name, team, market, side, line,
              price, snapshot_time
    optional: commence_time   (kickoff; snapshots after it are dropped)

  * market: pass_yds / rush_yds / rec_yds / receptions, or the common vendor
    spellings (player_reception_yds, "Receiving Yards", ...). Others are dropped.
  * side:   over / under (any case, or o / u).
  * price:  American odds, e.g. -110, +125 or EVEN.
  * times:  ISO 8601, e.g. 2023-10-01T16:55:00Z. A time WITHOUT an offset is
            read as UTC, whatever this machine's timezone is.

Rows that can't be used are dropped with a reason, never silently. The
pairing, kickoff filter, de-duplication, main-line choice and open/close logic
live in sql/loaders/odds_from_snapshots.sql; this script wires files to it and
prints where every input row went.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))  # so `src` imports when run as a script

from src.pipeline import ODDS_COLUMNS, register_udfs  # noqa: E402

LOADER_SQL = ROOT / "sql" / "loaders" / "odds_from_snapshots.sql"
DEFAULT_OUT = ROOT / "data" / "odds" / "odds.csv"

REQUIRED = ["book", "season", "week", "player_name", "team", "market", "side",
            "line", "price", "snapshot_time"]
OPTIONAL = ["commence_time"]

# Same columns, same order as the pipeline's odds file.
OUTPUT_COLUMNS = list(ODDS_COLUMNS)


def _sql_str(text: str) -> str:
    """Text as the inside of a SQL string literal (' doubled)."""
    return text.replace("'", "''")


def _sql_ident(name: str) -> str:
    """A column name as a quoted SQL identifier (" doubled)."""
    return '"' + name.replace('"', '""') + '"'


def read_header(con, path: Path) -> dict[str, str]:
    """Map each cleaned column name to the name DuckDB gives it.

    Asking DuckDB (instead of Python's csv module) means both sides agree on
    the names: DuckDB already drops the byte-order mark Excel puts at the start
    of a CSV and the spaces around names. strip() is a second safety net.
    """
    cols = con.execute(
        f"DESCRIBE SELECT * FROM read_csv('{_sql_str(str(path.resolve()))}',"
        " header = true, all_varchar = true)"
    ).fetchall()
    return {name.strip().lstrip("\ufeff"): name for name, *_ in cols}


def report_problem(report: list[tuple[str, int]]) -> str | None:
    """None if every input row is accounted for exactly once, else a message."""
    counts = dict(report)
    placed = sum(n for item, n in report if item not in ("input_rows", "output_lines"))
    if placed != counts["input_rows"]:
        return f"report accounts for {placed} rows but the file has {counts['input_rows']}"
    return None


def load(snapshots: Path, out: Path, source: str) -> list[tuple[str, int]]:
    """Run the loader. Writes `out` and returns the report rows."""
    con = duckdb.connect(":memory:")
    try:
        return _load(con, snapshots, out, source)
    finally:
        con.close()


def _load(con, snapshots: Path, out: Path, source: str) -> list[tuple[str, int]]:
    header = read_header(con, snapshots)
    missing = [c for c in REQUIRED if c not in header]
    if missing:
        raise ValueError(f"{snapshots} is missing required columns: {', '.join(missing)}")

    # Pick the columns we need BY NAME and give them our names. Everything is
    # read as text (all_varchar); the SQL converts it, so a bad cell becomes a
    # drop reason instead of crashing the whole file.
    select = [f"{_sql_ident(header[c])} AS {c}" for c in REQUIRED]
    select += [f"{_sql_ident(header[c])} AS {c}" if c in header
               else f"CAST(NULL AS VARCHAR) AS {c}"
               for c in OPTIONAL]
    select.append(f"'{_sql_str(source)}' AS source_label")

    con.execute("SET TimeZone = 'UTC'")  # offset-less times mean UTC everywhere
    register_udfs(con)                   # build_key: same player key as the pipeline
    con.execute(
        "CREATE VIEW raw_odds_snapshots AS SELECT " + ", ".join(select) +
        f" FROM read_csv('{_sql_str(str(snapshots.resolve()))}',"
        " header = true, all_varchar = true)"
    )
    con.execute(LOADER_SQL.read_text())
    report = con.execute("""
        SELECT item, n FROM loader_report
        ORDER BY CASE item WHEN 'input_rows' THEN 0 WHEN 'output_lines' THEN 2 ELSE 1 END,
                 item
    """).fetchall()
    problem = report_problem(report)
    if problem:
        raise RuntimeError(f"loader bug: {problem}; nothing written")
    out.parent.mkdir(parents=True, exist_ok=True)
    cols = ", ".join(OUTPUT_COLUMNS)
    con.execute(
        f"COPY (SELECT {cols} FROM odds_lines ORDER BY odds_id) "
        f"TO '{_sql_str(str(out.resolve()))}' (HEADER, DELIMITER ',')"
    )
    return report


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("snapshots", type=Path, help="odds snapshot CSV")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--source", default=None,
                        help="text for the source column (default: the input file name)")
    args = parser.parse_args(argv)
    if not args.snapshots.exists():
        sys.exit(f"load_odds: {args.snapshots} not found")

    try:
        report = load(args.snapshots, args.out, args.source or args.snapshots.name)
    except (ValueError, duckdb.Error) as exc:
        sys.exit(f"load_odds: {exc}")
    print(f"wrote {args.out}")
    for item, n in report:
        print(f"  {item:<24} {n:>8}")


if __name__ == "__main__":
    main()
