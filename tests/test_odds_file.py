"""How the pipeline reads an odds file (src/pipeline.py create_raw_views) and
how 03_market.sql labels markets. Code review findings S1 and S2.

S1: columns must be read BY NAME (any order, extra columns, BOM, padded
    names), and a bad cell must label one row instead of crashing the run.
S2: markets are normalised (case, spaces), and a market the model doesn't
    project is labelled 'unknown_market', not 'insufficient_history'.
"""

import csv
from pathlib import Path

import pytest

from src import pipeline
from src.pipeline import ODDS_COLUMNS, run_pipeline

ODDS_CSV = Path(__file__).resolve().parent / "fixtures" / "FAKE_odds.csv"

MARKETS = {"pass_yds", "rush_yds", "rec_yds", "receptions"}

COMPARE = ("SELECT s.odds_id, s.source, s.book, s.season, s.week, s.player_name, "
           "s.team_raw, s.market, s.open_line, s.open_over_price, s.open_under_price, "
           "s.close_line, s.close_over_price, s.close_under_price, m.match_status "
           "FROM stg_odds s JOIN market_lines m USING (odds_id) ORDER BY s.odds_id")


def fixture_rows():
    with open(ODDS_CSV, newline="") as fh:
        return list(csv.DictReader(fh))


def write_csv(path, header, rows, encoding="utf-8", header_names=None):
    """Write rows (dicts) under `header`; header_names overrides the text written."""
    with open(path, "w", newline="", encoding=encoding) as fh:
        w = csv.writer(fh)
        w.writerow(header_names or header)
        for r in rows:
            w.writerow([r.get(c, "") for c in header])
    return path


@pytest.fixture
def stats_path(stats_frame, tmp_path):
    path = tmp_path / "stats.parquet"
    stats_frame.to_parquet(path, index=False)
    return path


def run_rows(stats_path, odds_path):
    con = run_pipeline(stats_path=stats_path, odds_path=odds_path)
    try:
        return con.execute(COMPARE).fetchall()
    finally:
        con.close()


@pytest.fixture
def baseline(stats_path):
    """The fixture odds file read the normal way."""
    return run_rows(stats_path, ODDS_CSV)


# --------------------------------------------------------------------------- S1
def test_columns_in_a_different_order_are_read_by_name(stats_path, tmp_path, baseline):
    header = list(ODDS_COLUMNS)
    i, j = header.index("player_name"), header.index("team")
    header[i], header[j] = header[j], header[i]      # team before player_name
    header.append(header.pop(header.index("odds_id")))  # odds_id last
    odds = write_csv(tmp_path / "reordered.csv", header, fixture_rows())
    assert run_rows(stats_path, odds) == baseline


def test_extra_columns_are_ignored(stats_path, tmp_path, baseline):
    header = list(ODDS_COLUMNS)
    header.insert(3, "event_id")
    header.append("notes")
    rows = [{**r, "event_id": "evt-9", "notes": "x"} for r in fixture_rows()]
    odds = write_csv(tmp_path / "extra.csv", header, rows)
    assert run_rows(stats_path, odds) == baseline


def test_bom_and_padded_header_names_are_accepted(stats_path, tmp_path, baseline):
    header = list(ODDS_COLUMNS)
    odds = write_csv(tmp_path / "bom.csv", header, fixture_rows(), encoding="utf-8-sig",
                     header_names=[f" {c} " for c in header])
    assert run_rows(stats_path, odds) == baseline


def test_missing_column_is_a_clear_error(stats_path, tmp_path):
    header = [c for c in ODDS_COLUMNS if c != "close_line"]
    odds = write_csv(tmp_path / "short.csv", header, fixture_rows())
    with pytest.raises(ValueError, match="missing required columns: close_line"):
        run_pipeline(stats_path=stats_path, odds_path=odds)


def test_missing_odds_file_is_a_clear_error(stats_path, tmp_path):
    with pytest.raises(FileNotFoundError, match="No odds file"):
        run_pipeline(stats_path=stats_path, odds_path=tmp_path / "nope.csv")


def test_cli_reports_a_bad_odds_file_in_one_line(stats_path, tmp_path):
    header = [c for c in ODDS_COLUMNS if c != "market"]
    odds = write_csv(tmp_path / "short.csv", header, fixture_rows())
    with pytest.raises(SystemExit) as exc:
        pipeline.main(["--stats", str(stats_path), "--odds", str(odds), "--db", ":memory:"])
    assert "missing required columns: market" in str(exc.value)


def test_unreadable_cells_label_the_row_instead_of_crashing(stats_path, tmp_path):
    base = fixture_rows()[0]  # D.J. Moore, 2023 week 4, rec_yds: matched
    rows = [
        {**base, "odds_id": "1", "open_over_price": "+125"},   # plus sign is fine
        {**base, "odds_id": "2", "open_over_price": "abc"},
        {**base, "odds_id": "3", "season": "twenty23"},
        {**base, "odds_id": "4", "week": ""},
        {**base, "odds_id": "5", "open_line": "seventy"},
    ]
    odds = write_csv(tmp_path / "cells.csv", list(ODDS_COLUMNS), rows)
    con = run_pipeline(stats_path=stats_path, odds_path=odds)
    try:
        got = dict(con.execute(
            "SELECT odds_id, match_status FROM market_lines").fetchall())
        [(price,)] = con.execute(
            "SELECT open_over_price FROM stg_odds WHERE odds_id = 1").fetchall()
    finally:
        con.close()
    assert got == {1: "matched", 2: "bad_odds", 3: "bad_odds", 4: "bad_odds", 5: "bad_odds"}
    assert price == 125


def test_blank_odds_id_fails_its_own_check(stats_path, tmp_path):
    rows = fixture_rows()
    rows[0] = {**rows[0], "odds_id": ""}
    odds = write_csv(tmp_path / "noid.csv", list(ODDS_COLUMNS), rows)
    with pytest.raises(AssertionError) as exc:
        run_pipeline(stats_path=stats_path, odds_path=odds)
    message = str(exc.value)
    assert "stg_odds_missing_odds_id: 1" in message
    assert "odds_id_dupes" not in message  # a missing id is not a duplicate


# --------------------------------------------------------------------------- S2
def test_unknown_and_blank_markets_are_labelled_unknown_market(stats_path, tmp_path):
    base = fixture_rows()[0]
    rows = [
        {**base, "odds_id": "1", "market": "longest_reception"},
        {**base, "odds_id": "2", "market": ""},
        # unknown player AND unknown market: the row's own problem is reported first
        {**base, "odds_id": "3", "market": "anytime_td", "player_name": "Joe Nobody"},
    ]
    odds = write_csv(tmp_path / "markets.csv", list(ODDS_COLUMNS), rows)
    con = run_pipeline(stats_path=stats_path, odds_path=odds)
    try:
        got = dict(con.execute("SELECT odds_id, match_status FROM market_lines").fetchall())
    finally:
        con.close()
    assert got == {1: "unknown_market", 2: "unknown_market", 3: "unknown_market"}


def test_market_case_and_spaces_are_normalised(stats_path, tmp_path):
    base = fixture_rows()[0]
    rows = [
        {**base, "odds_id": "1", "market": "rec_yds"},
        {**base, "odds_id": "2", "market": " REC_YDS "},
        {**base, "odds_id": "3", "market": "Rec_Yds"},
    ]
    odds = write_csv(tmp_path / "spelling.csv", list(ODDS_COLUMNS), rows)
    con = run_pipeline(stats_path=stats_path, odds_path=odds)
    try:
        got = con.execute("""
            SELECT m.odds_id, s.market, m.match_status, m.p_over_model
            FROM market_lines m JOIN stg_odds s USING (odds_id) ORDER BY m.odds_id
        """).fetchall()
    finally:
        con.close()
    assert [(market, status) for _, market, status, _ in got] == [("rec_yds", "matched")] * 3
    assert got[1][3] == pytest.approx(got[0][3]) and got[2][3] == pytest.approx(got[0][3])


def test_market_list_in_03_matches_the_markets_02_builds(con, stats_path, tmp_path):
    # If 02_features.sql gains a market, 03's unknown_market list must gain it too.
    built = {m for (m,) in con.execute(
        "SELECT DISTINCT market FROM player_projections").fetchall()}
    assert built == MARKETS
    # And every built market, on a player-week that has a projection, matches.
    base = fixture_rows()[0]
    rows = [
        {**base, "odds_id": "1", "player_name": "Patrick Mahomes", "team": "KC",
         "week": "5", "market": "pass_yds", "open_line": "268.5", "close_line": "268.5"},
        {**base, "odds_id": "2", "player_name": "Christian McCaffrey", "team": "SF",
         "week": "5", "market": "rush_yds", "open_line": "85.5", "close_line": "85.5"},
        {**base, "odds_id": "3", "player_name": "Christian McCaffrey", "team": "SF",
         "week": "5", "market": "rec_yds", "open_line": "40.5", "close_line": "40.5"},
        {**base, "odds_id": "4", "player_name": "Christian McCaffrey", "team": "SF",
         "week": "5", "market": "receptions", "open_line": "5.5", "close_line": "5.5"},
    ]
    odds = write_csv(tmp_path / "all_markets.csv", list(ODDS_COLUMNS), rows)
    c = run_pipeline(stats_path=stats_path, odds_path=odds)
    try:
        statuses = dict(c.execute("SELECT market, match_status FROM market_lines").fetchall())
    finally:
        c.close()
    assert statuses == {m: "matched" for m in MARKETS}
