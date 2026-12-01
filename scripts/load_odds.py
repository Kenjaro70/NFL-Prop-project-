"""Convert sportsbook odds snapshots into the odds CSV the pipeline reads.

    python3 scripts/load_odds.py snapshots.csv --out data/odds/odds.csv
    make pipeline ODDS=data/odds/odds.csv

Input: a CSV with one row per (snapshot, book, player, market, side).

    required: book, season, week, player_name, team, market, side, line,
              price, snapshot_time
    optional: commence_time   (kickoff; snapshots after it are dropped)

  * market: pass_yds / rush_yds / rec_yds / receptions, or the common vendor
    spellings (player_reception_yds, "Receiving Yards", ...). Others are dropped.
  * side:   over / under (any case, or o / u).
  * price:  American odds, e.g. -110 or +125.
  * times:  ISO 8601 with an offset or Z, e.g. 2023-10-01T16:55:00Z.

The pairing, kickoff filter, main-line choice and open/close logic live in
sql/loaders/odds_from_snapshots.sql. This script only wires files to it and
prints what happened to every input row.
"""

from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parents[1]
LOADER_SQL = ROOT / "sql" / "loaders" / "odds_from_snapshots.sql"
DEFAULT_OUT = ROOT / "data" / "odds" / "odds.csv"

SNAPSHOT_COLUMNS = {
    "book": "VARCHAR",
    "season": "INTEGER",
    "week": "INTEGER",
    "player_name": "VARCHAR",
    "team": "VARCHAR",
    "market": "VARCHAR",
    "side": "VARCHAR",
    "line": "DOUBLE",
    "price": "INTEGER",
    "snapshot_time": "TIMESTAMPTZ",
    "commence_time": "TIMESTAMPTZ",
}
OPTIONAL = {"commence_time"}

# Column order of the pipeline's odds file (src/pipeline.py ODDS_COLUMNS).
OUTPUT_COLUMNS = [
    "source", "odds_id", "book", "season", "week", "player_name", "team", "market",
    "open_line", "open_over_price", "open_under_price",
    "close_line", "close_over_price", "close_under_price",
]


def _sql_str(text: str) -> str:
    return text.replace("'", "''")


def read_header(path: Path) -> list[str]:
    with open(path, newline="", encoding="utf-8") as fh:
        return [c.strip() for c in next(csv.reader(fh), [])]


def load(snapshots: Path, out: Path, source: str) -> list[tuple[str, int]]:
    """Run the loader. Writes `out` and returns the report rows."""
    header = read_header(snapshots)
    missing = [c for c in SNAPSHOT_COLUMNS if c not in header and c not in OPTIONAL]
    if missing:
        raise ValueError(f"{snapshots} is missing required columns: {', '.join(missing)}")

    present = {c: t for c, t in SNAPSHOT_COLUMNS.items() if c in header}
    columns = ", ".join(f"'{c}': '{t}'" for c, t in present.items())
    # A file without commence_time still gets the column, as NULL, so the SQL
    # can always refer to it.
    extra = "" if "commence_time" in present else ", CAST(NULL AS TIMESTAMPTZ) AS commence_time"

    con = duckdb.connect(":memory:")
    try:
        con.execute(
            "CREATE VIEW raw_odds_snapshots AS "
            f"SELECT *{extra}, '{_sql_str(source)}' AS source_label "
            f"FROM read_csv('{_sql_str(str(snapshots.resolve()))}', header = true, "
            f"columns = {{{columns}}})"
        )
        con.execute(LOADER_SQL.read_text())
        out.parent.mkdir(parents=True, exist_ok=True)
        cols = ", ".join(OUTPUT_COLUMNS)
        con.execute(
            f"COPY (SELECT {cols} FROM odds_lines ORDER BY odds_id) "
            f"TO '{_sql_str(str(out.resolve()))}' (HEADER, DELIMITER ',')"
        )
        return con.execute("""
            SELECT item, n FROM loader_report
            ORDER BY CASE item WHEN 'input_rows' THEN 0 WHEN 'output_lines' THEN 2 ELSE 1 END,
                     item
        """).fetchall()
    finally:
        con.close()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("snapshots", type=Path, help="odds snapshot CSV")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--source", default=None,
                        help="text for the source column (default: the input file name)")
    args = parser.parse_args(argv)
    if not args.snapshots.exists():
        sys.exit(f"{args.snapshots} not found")

    report = load(args.snapshots, args.out, args.source or args.snapshots.name)
    print(f"wrote {args.out}")
    for item, n in report:
        print(f"  {item:<24} {n:>8}")


if __name__ == "__main__":
    main()
