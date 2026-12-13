"""Offline tests for scripts/get_data.py (no network)."""

import os
from datetime import date, datetime

import pytest

from tests.helpers import load_script


@pytest.fixture(scope="module")
def get_data():
    return load_script("get_data")


def test_url_for_season(get_data):
    assert get_data.url_for_season(2023) == (
        "https://github.com/nflverse/nflverse-data/releases/download/"
        "player_stats/player_stats_2023.parquet"
    )


def test_dest_for_season(get_data, tmp_path):
    assert get_data.dest_for_season(2021, tmp_path) == tmp_path / "player_stats_2021.parquet"


def test_download_skips_existing_file(get_data, tmp_path, monkeypatch):
    dest = tmp_path / "player_stats_2023.parquet"
    dest.write_bytes(b"already here")

    def boom(*args, **kwargs):
        raise AssertionError("urlopen must not be called for an existing file")

    monkeypatch.setattr(get_data.urllib.request, "urlopen", boom)
    assert get_data.download("https://example.invalid/x.parquet", dest) is False
    assert dest.read_bytes() == b"already here"


class _FakeResponse:
    """Stands in for urlopen()'s response: serves bytes from a local file."""

    def __init__(self, path):
        self._fh = open(path, "rb")

    def read(self, n=-1):
        return self._fh.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._fh.close()


def test_bogus_download_is_rejected_and_cleaned_up(get_data, tmp_path, monkeypatch):
    bogus = tmp_path / "bogus.bin"
    bogus.write_bytes(b"<html>rate limited</html>")  # not a parquet file
    monkeypatch.setattr(get_data.urllib.request, "urlopen",
                        lambda url, timeout: _FakeResponse(bogus))
    dest = tmp_path / "out" / "player_stats_2023.parquet"
    dest.parent.mkdir()
    with pytest.raises(Exception):
        get_data.download("https://example.invalid/x.parquet", dest)
    assert not dest.exists()
    assert list(dest.parent.iterdir()) == []  # no leftover .part file


def test_good_download_is_verified_then_renamed(get_data, tmp_path, monkeypatch):
    import pandas as pd

    good = tmp_path / "good.parquet"
    pd.DataFrame({"player_id": ["a", "b"]}).to_parquet(good, index=False)
    monkeypatch.setattr(get_data.urllib.request, "urlopen",
                        lambda url, timeout: _FakeResponse(good))
    dest = tmp_path / "out" / "player_stats_2023.parquet"
    dest.parent.mkdir()
    assert get_data.download("https://example.invalid/x.parquet", dest) is True
    assert get_data.verify(dest) == 2
    assert [p.name for p in dest.parent.iterdir()] == [dest.name]


# --------------------------------------------------------------------------- refresh
def _set_saved_on(path, day):
    """Pretend the file was written at noon on `day`."""
    ts = datetime(day.year, day.month, day.day, 12).timestamp()
    os.utime(path, (ts, ts))


def _parquet(path, n=2):
    import pandas as pd

    pd.DataFrame({"player_id": [f"p{i}" for i in range(n)]}).to_parquet(path, index=False)
    return path


def test_season_is_over_on_march_first(get_data):
    assert get_data.season_over(2023) == date(2024, 3, 1)


def test_saved_before_season_ended_uses_the_file_time(get_data, tmp_path):
    f = _parquet(tmp_path / "player_stats_2023.parquet")
    _set_saved_on(f, date(2024, 2, 29))     # after the Super Bowl, before March 1
    assert get_data.saved_before_season_ended(f, 2023)
    _set_saved_on(f, date(2024, 3, 1))
    assert not get_data.saved_before_season_ended(f, 2023)


def test_copy_saved_mid_season_is_downloaded_again(get_data, tmp_path, monkeypatch, capsys):
    out = tmp_path / "raw"
    out.mkdir()
    old = _parquet(out / "player_stats_2023.parquet", n=2)   # weeks 1-10, say
    _set_saved_on(old, date(2023, 11, 15))
    fresh = _parquet(tmp_path / "fresh.parquet", n=5)         # the full season
    monkeypatch.setattr(get_data.urllib.request, "urlopen",
                        lambda url, timeout: _FakeResponse(fresh))
    get_data.main(["--seasons", "2023", "--out", str(out)])
    assert get_data.verify(old) == 5
    assert "refreshed" in capsys.readouterr().out


def test_copy_saved_after_the_season_is_reused(get_data, tmp_path, monkeypatch, capsys):
    out = tmp_path / "raw"
    out.mkdir()
    done = _parquet(out / "player_stats_2023.parquet", n=2)
    _set_saved_on(done, date(2024, 6, 1))

    def boom(*args, **kwargs):
        raise AssertionError("a finished season saved after it ended must not be fetched")

    monkeypatch.setattr(get_data.urllib.request, "urlopen", boom)
    get_data.main(["--seasons", "2023", "--out", str(out)])
    assert "(cached)" in capsys.readouterr().out
