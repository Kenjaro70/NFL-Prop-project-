"""Adversarial tests for the odds snapshot loader, the team-share features and
the Makefile `odds` / `pipeline ODDS=` targets.

All offline. Snapshot CSVs are invented and written to tmp_path. Stats come
from the `stats_frame` fixture (tests/conftest.py).

Report identity used throughout (from sql/loaders/odds_from_snapshots.sql):
    input_rows == sum(drop reasons) + unpaired + alternate_line + main_line
    alternate_line + main_line == 2 * count(paired)
where `paired` is the loader's table of usable over/under pairs (main AND
alternate lines, every snapshot), and input_rows equals the number of data
rows in the CSV.
"""

from __future__ import annotations

import csv
import importlib.util
import os
import shutil
import subprocess
import sys
import types
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
import pytest

from src.pipeline import run_pipeline

ROOT = Path(__file__).resolve().parents[1]

_spec = importlib.util.spec_from_file_location(
    "load_odds_adv", ROOT / "scripts" / "load_odds.py")
load_odds = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(load_odds)

HEADER = ["book", "season", "week", "player_name", "team", "market", "side",
          "line", "price", "snapshot_time", "commence_time"]
KICK = "2023-10-01T17:00:00Z"
T1 = "2023-09-26T12:00:00Z"
T2 = "2023-09-29T12:00:00Z"
T3 = "2023-10-01T16:50:00Z"
DROP_REASONS = {"missing_key", "unknown_market", "unknown_side", "missing_line_or_price",
                "invalid_price", "after_kickoff", "conflicting_price", "duplicate"}
PAIR_ITEMS = {"alternate_line", "main_line"}

FEATURE_COLS = ["n_prior_games", "avg_pass_yds_l6", "avg_rush_yds_l6", "avg_carries_l6",
                "avg_rec_yds_l6", "avg_targets_l6", "avg_receptions_l6",
                "avg_target_share_l6", "avg_carry_share_l6"]
PROJ_COLS = ["n_prior_games", "projection", "sd_prior", "n_sd_obs", "model_sd"]


# --------------------------------------------------------------------------- helpers
def row(side, line, price, snap=T1, *, player="DJ Moore", team="CHI", market="rec_yds",
        book="b", season=2023, week=4, kick=KICK):
    return {"book": book, "season": season, "week": week, "player_name": player,
            "team": team, "market": market, "side": side, "line": line, "price": price,
            "snapshot_time": snap, "commence_time": kick}


def pair(line, over, under, snap=T1, **kw):
    return [row("over", line, over, snap, **kw), row("under", line, under, snap, **kw)]


def write_snapshots(path, rows, header=HEADER, encoding="utf-8", header_text=None):
    with open(path, "w", newline="", encoding=encoding) as fh:
        if header_text is not None:
            fh.write(header_text + "\r\n")
            w = csv.DictWriter(fh, fieldnames=header)
        else:
            w = csv.DictWriter(fh, fieldnames=header)
            w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in header})
    return path


def read_rows(path):
    with open(path, newline="") as fh:
        return list(csv.DictReader(fh))


def n_data_rows(path, encoding="utf-8-sig"):
    with open(path, newline="", encoding=encoding) as fh:
        return sum(1 for _ in csv.reader(fh)) - 1


class _KeepOpen:
    """Wraps a DuckDB connection so load()'s con.close() leaves it readable."""

    def __init__(self, con):
        self._con = con

    def __getattr__(self, name):
        return getattr(self._con, name)

    def close(self):
        pass


def run_loader(snap, out, monkeypatch, source="FAKE"):
    """Call the real load_odds.load() and also return its `paired` row count."""
    holder = {}

    def connect(*a, **k):
        holder["con"] = duckdb.connect(*a, **k)
        return _KeepOpen(holder["con"])

    monkeypatch.setattr(load_odds, "duckdb", types.SimpleNamespace(connect=connect))
    report = dict(load_odds.load(snap, out, source=source))
    con = holder["con"]
    try:
        [(n_paired,)] = con.execute("SELECT count(*) FROM paired").fetchall()
    finally:
        con.close()
    return report, read_rows(out), n_paired


def assert_report_identity(report, snap, n_paired):
    assert report["input_rows"] == n_data_rows(snap)
    assert report["unpaired"] >= 0
    extra = set(report) - DROP_REASONS - PAIR_ITEMS - {"input_rows", "unpaired", "output_lines"}
    assert not extra, f"unexpected report items {extra}"
    dropped = sum(n for k, n in report.items() if k in DROP_REASONS)
    in_pairs = report["alternate_line"] + report["main_line"]
    assert in_pairs == 2 * n_paired, report
    assert report["input_rows"] == dropped + report["unpaired"] + in_pairs, report
    assert load_odds.report_problem(list(report.items())) is None


def load_rows(tmp_path, monkeypatch, rows, **kw):
    snap = write_snapshots(tmp_path / "snap.csv", rows, **kw)
    report, out_rows, n_paired = run_loader(snap, tmp_path / "odds.csv", monkeypatch)
    assert_report_identity(report, snap, n_paired)
    return report, out_rows


def oc(r):
    """(open_line, open_over, open_under, close_line, close_over, close_under)"""
    return (float(r["open_line"]), int(r["open_over_price"]), int(r["open_under_price"]),
            float(r["close_line"]), int(r["close_over_price"]), int(r["close_under_price"]))


# =========================================================================== 1. loader input
def test_exact_duplicate_rows_do_not_change_the_line(tmp_path, monkeypatch):
    # The opening snapshot is repeated verbatim (a common scrape artefact).
    # Exact duplicates carry no new information; the open must still be T1.
    rows = pair(70.5, -110, -110, T1) * 2 + pair(72.5, -110, -110, T3)
    _, out = load_rows(tmp_path, monkeypatch, rows)
    [r] = out
    assert oc(r) == (70.5, -110, -110, 72.5, -110, -110)


def test_conflicting_duplicate_side_is_not_used(tmp_path, monkeypatch):
    # Two different over prices at the same snapshot and line: can't tell which
    # is real, so that snapshot is unusable and the open falls to T2.
    rows = [row("over", 70.5, -110, T1), row("over", 70.5, -120, T1),
            row("under", 70.5, -110, T1)] + pair(71.5, -115, -105, T2)
    report, out = load_rows(tmp_path, monkeypatch, rows)
    [r] = out
    assert oc(r) == (71.5, -115, -105, 71.5, -115, -105)
    # spec: the two clashing overs are dropped as conflicting_price, which
    # leaves the T1 under alone (unpaired)
    assert report["conflicting_price"] == 2
    assert report["unpaired"] == 1


def test_snapshot_exactly_at_kickoff_is_kept_one_second_later_is_not(tmp_path, monkeypatch):
    # 13:00-04:00 is the same instant as the 17:00Z kickoff.
    rows = (pair(70.5, -110, -110, T1)
            + pair(73.5, -110, -110, "2023-10-01T13:00:00-04:00")
            + pair(90.5, -110, -110, "2023-10-01T17:00:01Z"))
    report, out = load_rows(tmp_path, monkeypatch, rows)
    [r] = out
    assert float(r["close_line"]) == 73.5
    assert report["after_kickoff"] == 2


def test_offset_and_z_times_compare_as_instants(tmp_path, monkeypatch):
    # 12:00-04:00 == 16:00Z, which is LATER than 15:00Z despite the smaller
    # wall-clock number; 13:30-04:00 == 17:30Z is after the 17:00Z kickoff.
    rows = (pair(70.5, -110, -110, "2023-10-01T15:00:00Z")
            + pair(71.5, -110, -110, "2023-10-01T12:00:00-04:00")
            + pair(95.5, -110, -110, "2023-10-01T13:30:00-04:00"))
    report, out = load_rows(tmp_path, monkeypatch, rows)
    [r] = out
    assert float(r["open_line"]) == 70.5
    assert float(r["close_line"]) == 71.5
    assert report["after_kickoff"] == 2


def test_naive_times_do_not_depend_on_machine_timezone(tmp_path):
    # snapshot_time without an offset: the output must not change with the
    # TZ of the machine running the loader (or the loader must refuse it).
    rows = (pair(70.5, -110, -110, "2023-10-01T12:00:00")
            + pair(72.5, -110, -110, "2023-10-01T16:50:00"))
    snap = write_snapshots(tmp_path / "snap.csv", rows)
    results = {}
    for tz in ("UTC", "America/New_York"):
        out = tmp_path / f"odds_{tz.replace('/', '_')}.csv"
        proc = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "load_odds.py"), str(snap),
             "--out", str(out), "--source", "FAKE"],
            capture_output=True, text=True, env={**os.environ, "TZ": tz}, cwd=ROOT)
        body = out.read_text() if out.exists() else None
        results[tz] = (proc.returncode, body,
                       proc.stdout.replace(str(out), "<out>"))
    assert results["UTC"] == results["America/New_York"]


def test_team_spelling_change_across_snapshots_is_one_line(tmp_path, monkeypatch):
    # Same book, player, market, week; the feed switches "CHI" -> "Chicago Bears".
    rows = (pair(70.5, -110, -110, T1, team="CHI")
            + pair(72.5, -110, -110, T3, team="Chicago Bears"))
    _, out = load_rows(tmp_path, monkeypatch, rows)
    assert len(out) == 1, [(r["team"], r["open_line"], r["close_line"]) for r in out]
    assert oc(out[0])[0::3] == (70.5, 72.5)


def test_name_spelling_change_across_snapshots_is_one_line(tmp_path, monkeypatch):
    rows = (pair(70.5, -110, -110, T1, player="D.J. Moore")
            + pair(72.5, -110, -110, T3, player="DJ Moore"))
    _, out = load_rows(tmp_path, monkeypatch, rows)
    assert len(out) == 1, [(r["player_name"], r["open_line"], r["close_line"]) for r in out]
    assert oc(out[0])[0::3] == (70.5, 72.5)


def test_empty_fields_are_dropped_with_a_reason(tmp_path, monkeypatch):
    rows = (pair(70.5, -110, -110, T1)
            + [row("over", "", -110, T2), row("under", 71.5, -110, T2)]      # no line
            + [row("over", 71.5, "", T3), row("under", 71.5, -110, T3)]      # no price
            + [row("", 71.5, -110, T3, market="receptions")]                 # no side
            + [row("over", 71.5, -110, T3, market="")])                      # no market
    report, out = load_rows(tmp_path, monkeypatch, rows)
    [r] = out
    assert oc(r) == (70.5, -110, -110, 70.5, -110, -110)
    assert report["missing_line_or_price"] == 2
    assert report["unknown_side"] == 1
    assert report["unknown_market"] == 1
    assert report["unpaired"] == 2


def test_snapshot_with_no_time_is_not_used_as_a_line(tmp_path, monkeypatch):
    # The only pair has an empty snapshot_time. Nothing proves it was taken
    # before kickoff (it may be a live price), so it must not become a line.
    rows = pair(99.5, -110, -110, "")
    _, out = load_rows(tmp_path, monkeypatch, rows)
    assert out == []


def test_utf8_bom_in_header_is_accepted(tmp_path, monkeypatch):
    # Excel "CSV UTF-8" exports start with a BOM.
    rows = pair(70.5, -110, -110, T1) + pair(72.5, -110, -110, T3)
    _, out = load_rows(tmp_path, monkeypatch, rows, encoding="utf-8-sig")
    [r] = out
    assert oc(r) == (70.5, -110, -110, 72.5, -110, -110)


def test_spaces_in_header_are_accepted(tmp_path, monkeypatch):
    rows = pair(70.5, -110, -110, T1) + pair(72.5, -110, -110, T3)
    _, out = load_rows(tmp_path, monkeypatch, rows,
                       header_text=", ".join(f" {c} " for c in HEADER))
    [r] = out
    assert (r["player_name"], r["team"], r["market"]) == ("DJ Moore", "CHI", "rec_yds")
    assert oc(r) == (70.5, -110, -110, 72.5, -110, -110)


def test_columns_in_a_different_order_are_read_by_name(tmp_path, monkeypatch):
    # Every required column is present, but team comes before player_name.
    header = ["book", "season", "week", "team", "player_name", "market", "side",
              "line", "price", "snapshot_time", "commence_time"]
    rows = pair(70.5, -110, -110, T1)
    try:
        _, out = load_rows(tmp_path, monkeypatch, rows, header=header)
    except ValueError:
        return  # refusing the file outright is also acceptable
    [r] = out
    assert (r["player_name"], r["team"]) == ("DJ Moore", "CHI")


def test_extra_vendor_column_is_ignored(tmp_path, monkeypatch):
    header = HEADER + ["event_id"]
    rows = [dict(r, event_id="abc123") for r in pair(70.5, -110, -110, T1)]
    _, out = load_rows(tmp_path, monkeypatch, rows, header=header)
    [r] = out
    assert oc(r) == (70.5, -110, -110, 70.5, -110, -110)


def test_plus_sign_and_even_prices(tmp_path, monkeypatch):
    rows = pair(70.5, "+125", "-150", T1) + pair(70.5, "+100", "-100", T3)
    _, out = load_rows(tmp_path, monkeypatch, rows)
    [r] = out
    assert oc(r) == (70.5, 125, -150, 70.5, 100, -100)


def test_book_posting_only_overs_gives_no_line(tmp_path, monkeypatch):
    rows = [row("over", 70.5, -110, t) for t in (T1, T2, T3)]
    report, out = load_rows(tmp_path, monkeypatch, rows)
    assert out == []
    assert report["unpaired"] == 3
    assert report["output_lines"] == 0


def test_main_line_moves_between_open_and_close(tmp_path, monkeypatch):
    rows = (pair(4.5, -180, 150, T1, market="receptions")
            + pair(5.5, -110, -110, T1, market="receptions")
            + pair(5.5, 150, -180, T3, market="receptions")
            + pair(6.5, -110, -110, T3, market="receptions"))
    _, out = load_rows(tmp_path, monkeypatch, rows)
    [r] = out
    assert oc(r) == (5.5, -110, -110, 6.5, -110, -110)


def test_identical_alternate_prices_tie_to_lower_line(tmp_path, monkeypatch):
    rows = (pair(5.5, -110, -110, T1, market="receptions")
            + pair(4.5, -110, -110, T1, market="receptions"))
    _, out = load_rows(tmp_path, monkeypatch, rows)
    [r] = out
    assert float(r["open_line"]) == 4.5


def test_mirror_priced_lines_tie_to_lower_line(tmp_path, monkeypatch):
    # 4.5 at -130/+110 and 5.5 at +110/-130 are exactly equally far from a
    # coin flip (no-vig P(over) 0.5427 vs 0.4573). PLAN 5.1: ties -> lower line.
    rows = (pair(4.5, -130, 110, T1, market="receptions")
            + pair(5.5, 110, -130, T1, market="receptions"))
    _, out = load_rows(tmp_path, monkeypatch, rows)
    [r] = out
    assert float(r["open_line"]) == 4.5


def test_season_and_week_as_quoted_strings(tmp_path, monkeypatch):
    rows = (pair(70.5, -110, -110, T1, season="2023", week="4")
            + pair(72.5, -110, -110, T3, season=" 2023 ", week=" 4 "))
    _, out = load_rows(tmp_path, monkeypatch, rows)
    [r] = out
    assert (r["season"], r["week"]) == ("2023", "4")
    assert oc(r)[0::3] == (70.5, 72.5)


def test_report_identity_on_a_messy_mixed_file(tmp_path, monkeypatch):
    rows = (pair(70.5, -110, -110, T1) * 2
            + [row("over", 70.5, -110, T2), row("over", 70.5, -115, T2),
               row("under", 70.5, -105, T2)]
            + pair(71.5, 0, -110, T2)
            + pair(72.5, -110, -110, T3)
            + pair(80.5, -110, -110, "2023-10-01T18:00:00Z")
            + [row("yes", 70.5, -110, T1), row("over", 1.5, 120, T1, market="anytime_td"),
               row("over", "", -110, T1)]
            + pair(5.5, -110, -110, T1, market="receptions")
            + pair(4.5, -180, 150, T1, market="receptions")
            + [row("over", 9.5, -110, T1, market="receptions")])
    report, out = load_rows(tmp_path, monkeypatch, rows)
    assert report["input_rows"] == len(rows)
    assert report["output_lines"] == len(out)


# =========================================================================== 2. loader -> pipeline
def _fixture_snapshots():
    rows = []
    # D.J. Moore 2023 wk4 (fixture name "DJ Moore"), line move + after-kickoff
    rows += pair(70.5, -110, -110, T1, player="D.J. Moore")
    rows += pair(72.5, -115, -105, T3, player="D.J. Moore")
    rows += pair(90.5, -110, -110, "2023-10-01T18:00:00Z", player="D.J. Moore")
    # Hollywood Brown on KC after the trade, ARZ alias before it
    rows += pair(4.5, -130, 110, "2023-10-05T12:00:00Z", player="Hollywood Brown",
                 team="KC", market="receptions", week=5, kick="2023-10-08T00:20:00Z")
    rows += pair(56.5, -110, -110, "2023-09-15T12:00:00Z", player="Hollywood Brown",
                 team="ARZ", week=2, kick="2023-09-17T20:25:00Z")
    # Kelce full team name, alt lines, two books
    for book in ("b1", "b2"):
        rows += pair(5.5, -110, -110, "2023-10-05T12:00:00Z", book=book,
                     player="Travis Kelce", team="Kansas City Chiefs",
                     market="Receptions", week=5, kick="2023-10-08T00:20:00Z")
        rows += pair(4.5, -180, 150, "2023-10-05T12:00:00Z", book=book,
                     player="Travis Kelce", team="Kansas City Chiefs",
                     market="Receptions", week=5, kick="2023-10-08T00:20:00Z")
    # ambiguous Mike Williams, unknown player
    rows += pair(52.5, -110, -110, "2023-09-22T12:00:00Z", player="Mike Williams",
                 team="LAC", week=3, kick="2023-09-24T20:25:00Z")
    rows += pair(30.5, -110, -110, "2023-09-15T12:00:00Z", player="Joe Nobody",
                 team="NYJ", week=2, kick="2023-09-17T17:00:00Z")
    # Mahomes pass yds
    rows += pair(268.5, -110, -110, "2023-10-12T20:00:00Z", player="Patrick Mahomes",
                 team="KC", market="player_pass_yds", week=6, kick="2023-10-13T00:15:00Z")
    return rows


def test_loader_output_runs_through_pipeline_without_fanout(tmp_path, monkeypatch,
                                                            stats_frame):
    rows = _fixture_snapshots()
    report, out = load_rows(tmp_path, monkeypatch, rows)
    assert report["output_lines"] == len(out) == 8
    stats = tmp_path / "stats.parquet"
    stats_frame.to_parquet(stats, index=False)
    con = run_pipeline(stats_path=stats, odds_path=tmp_path / "odds.csv")  # checks run
    try:
        [(n_stg, n_ml, n_ids, n_bets, n_matched)] = con.execute("""
            SELECT (SELECT count(*) FROM stg_odds),
                   (SELECT count(*) FROM market_lines),
                   (SELECT count(DISTINCT odds_id) FROM market_lines),
                   (SELECT count(*) FROM bet_results),
                   (SELECT count(*) FROM market_lines WHERE match_status = 'matched')
        """).fetchall()
        assert n_stg == n_ml == n_ids == len(out)
        assert n_bets == n_matched
        status = dict(con.execute("""
            SELECT player_name || '|' || book || '|' || week, match_status
            FROM market_lines""").fetchall())
        assert status["D.J. Moore|b|4"] == "matched"
        assert status["Hollywood Brown|b|5"] == "matched"
        assert status["Travis Kelce|b1|5"] == status["Travis Kelce|b2|5"] == "matched"
        assert status["Mike Williams|b|3"] == "ambiguous_name"
        assert status["Joe Nobody|b|2"] == "no_player"
        [(src,)] = con.execute("SELECT DISTINCT source FROM stg_odds").fetchall()
        assert src == "FAKE"
    finally:
        con.close()


def test_team_spelling_change_does_not_double_count_bets(tmp_path, monkeypatch,
                                                         stats_frame):
    # One book, one Kelce receptions line in 2023 week 5; only the team
    # spelling differs between snapshots. Must be graded as ONE bet.
    kw = dict(player="Travis Kelce", market="receptions", week=5,
              kick="2023-10-08T00:20:00Z")
    rows = (pair(5.5, -110, -110, "2023-10-05T12:00:00Z", team="KC", **kw)
            + pair(5.5, -125, 105, "2023-10-07T20:00:00Z", team="Kansas City Chiefs", **kw))
    load_rows(tmp_path, monkeypatch, rows)
    stats = tmp_path / "stats.parquet"
    stats_frame.to_parquet(stats, index=False)
    con = run_pipeline(stats_path=stats, odds_path=tmp_path / "odds.csv")
    try:
        [(n,)] = con.execute("""
            SELECT count(*) FROM bet_results
            WHERE player_id = '00-0000005' AND season = 2023 AND week = 5
              AND market = 'receptions'""").fetchall()
        assert n == 1
    finally:
        con.close()


def test_pipeline_accepts_loader_output_with_no_lines(tmp_path, monkeypatch, stats_frame):
    rows = [row("over", 70.5, -110, T1)]
    report, out = load_rows(tmp_path, monkeypatch, rows)
    assert out == [] and report["output_lines"] == 0
    stats = tmp_path / "stats.parquet"
    stats_frame.to_parquet(stats, index=False)
    con = run_pipeline(stats_path=stats, odds_path=tmp_path / "odds.csv")
    try:
        assert con.execute("SELECT count(*) FROM market_lines").fetchall() == [(0,)]
    finally:
        con.close()


# =========================================================================== 3. share leakage
def _features(con):
    return con.sql(f"""
        SELECT player_id, season, week, week_index, {', '.join(FEATURE_COLS)}
        FROM player_features ORDER BY player_id, season, week""").df()


def _projections(con):
    return con.sql(f"""
        SELECT player_id, season, week, week_index, market, {', '.join(PROJ_COLS)}
        FROM player_projections ORDER BY player_id, season, week, market""").df()


def _run_both(stats_frame, mutated, run_on_frame, tmp_path):
    out = []
    for name, df in (("base", stats_frame), ("mut", mutated)):
        (tmp_path / name).mkdir()
        con = run_on_frame(df, tmp_path / name)
        try:
            out.append((_features(con), _projections(con)))
        finally:
            con.close()
    return out


def _assert_unchanged_through(base, mut, cutoff):
    for b, m in zip(base, mut):
        b = b[b.week_index <= cutoff].reset_index(drop=True)
        m = m[m.week_index <= cutoff].reset_index(drop=True)
        pd.testing.assert_frame_equal(b, m, check_exact=True)


def _row(f, pid, season, week, col):
    return f.loc[(f.player_id == pid) & (f.season == season) & (f.week == week), col].iloc[0]


def test_teammate_mutation_never_changes_features_at_or_before_that_week(
        stats_frame, run_on_frame, tmp_path):
    # Kelce (KC) 2023 week 4: +40 targets, +25 carries. That moves the KC team
    # totals, i.e. Mahomes' and Brown's week-4 shares.
    df = stats_frame.copy()
    m = (df.player_id == "00-0000005") & (df.season == 2023) & (df.week == 4)
    df.loc[m, "targets"] += 40
    df.loc[m, "carries"] += 25
    (bf, bp), (mf, mp) = _run_both(stats_frame, df, run_on_frame, tmp_path)
    _assert_unchanged_through((bf, bp), (mf, mp), 202304)
    # the mutation does reach teammates' LATER games
    assert _row(mf, "00-0000004", 2023, 5, "avg_target_share_l6") \
        < _row(bf, "00-0000004", 2023, 5, "avg_target_share_l6")
    assert _row(mf, "00-0000001", 2023, 5, "avg_carry_share_l6") \
        < _row(bf, "00-0000001", 2023, 5, "avg_carry_share_l6")


def test_trade_at_week_t_never_changes_features_at_or_before_t(
        stats_frame, run_on_frame, tmp_path):
    # Move Marquise Brown's 2023 week-4 game from KC to SEA. KC's and SEA's
    # week-4 team totals change, so Kelce's and Walker's week-4 shares change.
    df = stats_frame.copy()
    m = (df.player_id == "00-0000004") & (df.season == 2023) & (df.week == 4)
    df.loc[m, "recent_team"] = "SEA"
    (bf, bp), (mf, mp) = _run_both(stats_frame, df, run_on_frame, tmp_path)
    _assert_unchanged_through((bf, bp), (mf, mp), 202304)
    assert _row(mf, "00-0000005", 2023, 5, "avg_target_share_l6") \
        > _row(bf, "00-0000005", 2023, 5, "avg_target_share_l6")
    assert _row(mf, "00-0000006", 2023, 5, "avg_target_share_l6") \
        < _row(bf, "00-0000006", 2023, 5, "avg_target_share_l6")


def test_two_unknown_team_players_are_not_pooled(stats_frame, run_on_frame, tmp_path):
    df = stats_frame.copy()
    df.loc[df.player_id.isin(["00-0000003", "00-0000007"]), "recent_team"] = "XXX"
    con = run_on_frame(df, tmp_path)  # run_checks must pass
    try:
        rows = con.execute("""
            SELECT player_id, count(*), count(avg_target_share_l6), count(avg_carry_share_l6)
            FROM player_features WHERE player_id IN ('00-0000003', '00-0000007')
            GROUP BY player_id ORDER BY player_id""").fetchall()
        assert rows == [("00-0000003", 12, 0, 0), ("00-0000007", 12, 0, 0)]
        [(n,)] = con.execute("SELECT count(*) FROM player_features").fetchall()
        assert n == 101
    finally:
        con.close()


def test_team_week_with_zero_carries_or_targets_is_skipped_not_zero(
        stats_frame, run_on_frame, tmp_path):
    # Walker is SEA's only player; DJ Moore is CHI's only player. Zero out the
    # whole team's carries / targets in 2023 week 3. The share that game is
    # NULL (0/0), and the next game's average must skip it, staying 1.0.
    df = stats_frame.copy()
    wk3 = (df.season == 2023) & (df.week == 3)
    df.loc[wk3 & (df.player_id == "00-0000006"), "carries"] = 0
    df.loc[wk3 & (df.player_id == "00-0000003"), "targets"] = 0
    con = run_on_frame(df, tmp_path)
    try:
        f = _features(con)
        assert _row(f, "00-0000006", 2023, 4, "avg_carry_share_l6") == pytest.approx(1.0)
        assert _row(f, "00-0000003", 2023, 4, "avg_target_share_l6") == pytest.approx(1.0)
        # plain count averages DO include the zero game
        assert _row(f, "00-0000003", 2023, 4, "avg_targets_l6") \
            < _row(f, "00-0000003", 2023, 3, "avg_targets_l6") + 1
        assert not np.isnan(_row(f, "00-0000006", 2023, 4, "avg_carry_share_l6"))
    finally:
        con.close()


def test_all_prior_team_weeks_zero_gives_null_share_average(stats_frame, run_on_frame,
                                                            tmp_path):
    # Walker: zero carries in every 2022 game -> SEA total 0 each week ->
    # every share NULL -> his 2022 averages are NULL (not 0, not an error).
    df = stats_frame.copy()
    df.loc[(df.player_id == "00-0000006") & (df.season == 2022), "carries"] = 0
    con = run_on_frame(df, tmp_path)
    try:
        f = _features(con)
        w = f[(f.player_id == "00-0000006") & (f.season == 2022)]
        assert w["avg_carry_share_l6"].isna().all()
        assert _row(f, "00-0000006", 2023, 2, "avg_carry_share_l6") == pytest.approx(1.0)
    finally:
        con.close()


# =========================================================================== 4. Makefile
def _repo_copy(dst: Path, stats_frame) -> Path:
    shutil.copytree(ROOT, dst, ignore=shutil.ignore_patterns(
        ".git", "data", "__pycache__", ".pytest_cache"))
    (dst / "data" / "raw").mkdir(parents=True)
    stats_frame.to_parquet(dst / "data" / "raw" / "player_stats_2023.parquet", index=False)
    return dst


def _make(repo, *args):
    return subprocess.run(["make", "-C", str(repo), *args, f"PY={sys.executable}"],
                          capture_output=True, text=True)


def test_make_odds_without_snapshots_prints_usage_and_exits_2(tmp_path, stats_frame):
    repo = _repo_copy(tmp_path / "repo", stats_frame)
    proc = _make(repo, "odds")
    assert proc.returncode == 2
    assert "usage: make odds SNAPSHOTS=path/to/snapshots.csv" in proc.stdout + proc.stderr
    assert not (repo / "data" / "odds").exists()


def test_make_odds_then_make_pipeline_with_odds(tmp_path, stats_frame):
    real_db = ROOT / "data" / "nfl.duckdb"
    before = real_db.stat().st_mtime_ns if real_db.exists() else None
    repo = _repo_copy(tmp_path / "repo", stats_frame)
    snap = write_snapshots(tmp_path / "FAKE_snaps.csv", _fixture_snapshots())
    proc = _make(repo, "odds", f"SNAPSHOTS={snap}")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    odds = repo / "data" / "odds" / "odds.csv"
    assert len(read_rows(odds)) == 8
    proc = _make(repo, "pipeline", f"ODDS={odds}")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "USING FAKE ODDS" in proc.stdout  # source column says FAKE_snaps.csv
    assert "market_lines" in proc.stdout
    assert (repo / "data" / "nfl.duckdb").exists()
    after = real_db.stat().st_mtime_ns if real_db.exists() else None
    assert before == after


def test_make_odds_snapshots_path_with_space(tmp_path, stats_frame):
    repo = _repo_copy(tmp_path / "repo", stats_frame)
    d = tmp_path / "my odds"
    d.mkdir()
    snap = write_snapshots(d / "snaps.csv", pair(70.5, -110, -110, T1))
    proc = _make(repo, "odds", f"SNAPSHOTS={snap}")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert len(read_rows(repo / "data" / "odds" / "odds.csv")) == 1
