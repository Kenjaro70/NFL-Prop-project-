"""Plain helper functions and constants shared by several test files.

Tests import these (`from tests.helpers import ...`). Fixtures, which pytest
injects by name, live in conftest.py instead; conftest itself uses this module.
"""

import csv
import importlib.util
from functools import lru_cache
from pathlib import Path

from src.pipeline import ODDS_COLUMNS, run_pipeline

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
ODDS_CSV = FIXTURES / "FAKE_odds.csv"
SNAPSHOTS_CSV = FIXTURES / "FAKE_odds_snapshots.csv"

# Column order of the pipeline's odds file.
ODDS_HEADER = list(ODDS_COLUMNS)

# Stat columns of the nflverse player_stats file that the fixture fills in.
YARD_COLS = ["passing_yards", "rushing_yards", "receiving_yards"]
COUNT_COLS = ["completions", "attempts", "carries", "receptions", "targets"]

# Pre-game feature columns of player_features (no actuals).
FEATURE_COLS = [
    "n_prior_games",
    "avg_pass_yds_l6",
    "avg_rush_yds_l6",
    "avg_carries_l6",
    "avg_rec_yds_l6",
    "avg_targets_l6",
    "avg_receptions_l6",
    "avg_target_share_l6",
    "avg_carry_share_l6",
]

# Player ids from the stats fixture (conftest.PLAYERS).
MAHOMES = "00-0000001"
DJ_MOORE = "00-0000003"
KELCE = "00-0000005"


@lru_cache(maxsize=None)
def load_script(name):
    """Import scripts/<name>.py as a module (scripts/ is not a package).

    Cached, so every test file shares one module object; monkeypatch undoes
    its changes after each test, so sharing is safe.
    """
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def rows(con, sql):
    """All result rows of a query, as tuples."""
    return con.execute(sql).fetchall()


def frame(con, sql):
    """The result of a query, as a pandas DataFrame."""
    return con.sql(sql).df()


def read_csv_rows(path):
    """A CSV file as a list of dicts, one per data row."""
    with open(path, newline="") as fh:
        return list(csv.DictReader(fh))


def write_csv(path, header, records, *, encoding="utf-8", header_text=None):
    """Write a CSV file and return its path.

    Each record is either a dict (looked up by the header names; a missing key
    is written blank) or a sequence already in header order. header_text, if
    given, is written as the header line exactly as is, for tests about odd
    headers (padding, a byte-order mark via encoding="utf-8-sig").
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding=encoding) as fh:
        w = csv.writer(fh)
        if header_text is None:
            w.writerow(header)
        else:
            fh.write(header_text + "\r\n")
        for r in records:
            w.writerow([r.get(c, "") for c in header] if isinstance(r, dict) else r)
    return path


def write_stats(df, directory, name="player_stats_fixture.parquet"):
    """Write a stats DataFrame as parquet in `directory`; return the path."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    df.to_parquet(path, index=False)
    return path


def run_on(df, directory, odds_path=None):
    """Run the whole pipeline on a stats DataFrame and an odds file
    (default: the FAKE odds fixture). Returns the open connection."""
    stats = write_stats(df, directory)
    return run_pipeline(stats_path=stats, odds_path=odds_path or ODDS_CSV)
