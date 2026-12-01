"""Tests for scripts/load_odds.py + sql/loaders/odds_from_snapshots.sql.

The input fixture FAKE_odds_snapshots.csv is invented. Each group of rows
exercises one rule (see tests/fixtures/README.md)."""

import csv
import importlib.util
from pathlib import Path

import pytest

from src.pipeline import run_pipeline

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOTS = ROOT / "tests" / "fixtures" / "FAKE_odds_snapshots.csv"

_spec = importlib.util.spec_from_file_location("load_odds", ROOT / "scripts" / "load_odds.py")
load_odds = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(load_odds)


def read_rows(path):
    with open(path, newline="") as fh:
        return list(csv.DictReader(fh))


def write_rows(path, header, rows):
    with open(path, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(header)
        w.writerows(rows)
    return path


@pytest.fixture
def loaded(tmp_path):
    out = tmp_path / "odds.csv"
    report = dict(load_odds.load(SNAPSHOTS, out, source="FAKE"))
    rows = read_rows(out)
    by = {(r["book"], r["player_name"], r["market"]): r for r in rows}
    return out, report, rows, by


def test_snapshot_fixture_is_labeled_fake():
    assert "FAKE" in SNAPSHOTS.name


def test_report_accounts_for_every_input_row(loaded):
    _, report, _, _ = loaded
    assert report == {
        "input_rows": 27,
        "after_kickoff": 2,
        "invalid_price": 1,
        "unknown_market": 1,
        "unknown_side": 1,
        "unpaired": 2,
        "alternate_line": 4,   # Kelce's 4.5 and 6.5 alternates (2 pairs)
        "main_line": 16,       # 8 pairs used as main lines
        "output_lines": 5,
    }
    assert load_odds.report_problem(list(report.items())) is None


def test_output_has_pipeline_columns_in_order(loaded):
    out, _, rows, _ = loaded
    with open(out, newline="") as fh:
        header = next(csv.reader(fh))
    assert header == load_odds.OUTPUT_COLUMNS
    assert all(r["source"] == "FAKE" for r in rows)


def test_one_row_per_book_player_market(loaded):
    _, _, rows, _ = loaded
    keys = [(r["book"], r["season"], r["week"], r["player_name"], r["team"], r["market"])
            for r in rows]
    assert len(keys) == len(set(keys))
    assert [int(r["odds_id"]) for r in rows] == list(range(1, len(rows) + 1))


def test_open_is_first_snapshot_close_is_last_before_kickoff(loaded):
    _, _, _, by = loaded
    r = by[("fakebook", "D.J. Moore", "rec_yds")]
    assert (float(r["open_line"]), int(r["open_over_price"]), int(r["open_under_price"])) \
        == (70.5, -110, -110)
    # 72.5 at 16:50Z is the close; 80.5 at 18:00Z is after the 17:00Z kickoff
    assert (float(r["close_line"]), int(r["close_over_price"]), int(r["close_under_price"])) \
        == (72.5, -110, -110)


def test_alternate_lines_keep_the_main_line(loaded):
    _, _, _, by = loaded
    r = by[("fakebook", "Travis Kelce", "receptions")]  # "Receptions" normalised
    assert float(r["open_line"]) == 5.5       # not the 4.5 alt at -180/+150
    assert float(r["close_line"]) == 5.5      # not the 6.5 alt at +160/-195
    assert (int(r["close_over_price"]), int(r["close_under_price"])) == (100, -120)


def test_lone_side_snapshot_is_skipped(loaded):
    _, _, _, by = loaded
    r = by[("fakebook", "Christian McCaffrey", "rush_yds")]  # player_rush_yds alias
    # the 09-28 snapshot had only an over; the open is the first PAIRED one
    assert (float(r["open_line"]), int(r["open_over_price"]), int(r["open_under_price"])) \
        == (85.5, -120, -100)


def test_each_book_is_its_own_line(loaded):
    _, _, _, by = loaded
    assert float(by[("fakebook", "Patrick Mahomes", "pass_yds")]["open_line"]) == 268.5
    assert float(by[("otherbook", "Patrick Mahomes", "pass_yds")]["open_line"]) == 270.5


def test_lines_with_no_valid_pair_produce_no_output(loaded):
    _, _, _, by = loaded
    assert ("fakebook", "D.J. Moore", "receptions") not in by   # price 0 -> invalid
    assert not any(m == "rec_yds" and p == "Travis Kelce" for _, p, m in by)  # side 'yes'


def test_loaded_odds_run_through_the_pipeline(loaded, stats_frame, tmp_path):
    out, _, _, _ = loaded
    stats = tmp_path / "stats.parquet"
    stats_frame.to_parquet(stats, index=False)
    con = run_pipeline(stats_path=stats, odds_path=out)  # run_checks must pass
    try:
        rows = con.execute(
            "SELECT odds_id, match_status FROM market_lines ORDER BY odds_id").fetchall()
        assert len(rows) == 5
        assert {s for _, s in rows} == {"matched"}
    finally:
        con.close()


def test_file_without_commence_time_keeps_every_snapshot(tmp_path):
    src = read_rows(SNAPSHOTS)
    header = [c for c in src[0] if c != "commence_time"]
    snap = write_rows(tmp_path / "snap.csv", header, [[r[c] for c in header] for r in src])
    out = tmp_path / "odds.csv"
    report = dict(load_odds.load(snap, out, source="FAKE"))
    assert "after_kickoff" not in report
    by = {(r["book"], r["player_name"], r["market"]): r for r in read_rows(out)}
    # with no kickoff time, the 18:00Z snapshot is the last one -> the close
    assert float(by[("fakebook", "D.J. Moore", "rec_yds")]["close_line"]) == 80.5


def test_plus_sign_prices_are_read(tmp_path):
    header = ["book", "season", "week", "player_name", "team", "market", "side",
              "line", "price", "snapshot_time"]
    snap = write_rows(tmp_path / "snap.csv", header, [
        ["b", 2023, 1, "DJ Moore", "CHI", "rec_yds", "over", 60.5, "+125", "2023-09-08T12:00:00Z"],
        ["b", 2023, 1, "DJ Moore", "CHI", "rec_yds", "under", 60.5, "-150", "2023-09-08T12:00:00Z"],
    ])
    out = tmp_path / "odds.csv"
    load_odds.load(snap, out, source="test")
    [row] = read_rows(out)
    assert (int(row["open_over_price"]), int(row["open_under_price"])) == (125, -150)


def test_missing_required_column_is_a_clear_error(tmp_path):
    snap = write_rows(tmp_path / "snap.csv", ["book", "season"], [["b", 2023]])
    with pytest.raises(ValueError, match="missing required columns: week"):
        load_odds.load(snap, tmp_path / "odds.csv", source="test")


def test_cli_writes_the_file(tmp_path, capsys):
    out = tmp_path / "sub" / "odds.csv"
    load_odds.main([str(SNAPSHOTS), "--out", str(out), "--source", "FAKE"])
    assert out.exists()
    printed = capsys.readouterr().out
    assert "output_lines" in printed and "after_kickoff" in printed


def test_unreadable_price_drops_one_row_not_the_file(tmp_path):
    header = ["book", "season", "week", "player_name", "team", "market", "side",
              "line", "price", "snapshot_time"]
    snap = write_rows(tmp_path / "snap.csv", header, [
        ["b", 2023, 1, "DJ Moore", "CHI", "rec_yds", "over", 60.5, "abc", "2023-09-08T12:00:00Z"],
        ["b", 2023, 1, "DJ Moore", "CHI", "rec_yds", "under", 60.5, "-110", "2023-09-08T12:00:00Z"],
        ["b", 2023, 1, "DJ Moore", "CHI", "rec_yds", "over", 61.5, "-110", "2023-09-09T12:00:00Z"],
        ["b", 2023, 1, "DJ Moore", "CHI", "rec_yds", "under", 61.5, "-110", "2023-09-09T12:00:00Z"],
    ])
    out = tmp_path / "odds.csv"
    report = dict(load_odds.load(snap, out, source="test"))
    assert report["invalid_price"] == 1
    assert report["unpaired"] == 1          # the -110 under left without its over
    [row] = read_rows(out)
    assert float(row["open_line"]) == 61.5


def test_cli_reports_bad_input_without_a_traceback(tmp_path):
    snap = write_rows(tmp_path / "snap.csv", ["book", "season"], [["b", 2023]])
    with pytest.raises(SystemExit) as exc:
        load_odds.main([str(snap), "--out", str(tmp_path / "odds.csv")])
    assert "missing required columns" in str(exc.value)


def test_report_problem_catches_rows_that_go_missing():
    good = [("input_rows", 4), ("unpaired", 2), ("main_line", 2), ("output_lines", 1)]
    bad = [("input_rows", 5), ("unpaired", 2), ("main_line", 2), ("output_lines", 1)]
    assert load_odds.report_problem(good) is None
    assert "accounts for 4 rows but the file has 5" in load_odds.report_problem(bad)
