"""Play counting: late plays count once, and one song under two artist spellings is one song."""
import logging

import pytest

import monitor


@pytest.fixture
def db(monkeypatch, tmp_path):
    logger = logging.Logger("test")
    logger.propagate = False
    monkeypatch.setattr(monitor, "_logger", logger)
    monkeypatch.setattr(monitor, "DATABASE_PATH", tmp_path / "monitor.db")
    monitor.init_database()


def play(at, artist="1tbsp", track="Somebody Pay Nina", album="megacity1000"):
    return {"artist": artist, "track": track, "album": album, "timestamp": at}


def counts():
    conn = monitor.db_connect()
    out = {r["artist"]: r["play_count"] for r in conn.execute("SELECT artist, play_count FROM tracks")}
    conn.close()
    return out


def test_overlapping_reads_count_each_play_once_and_late_plays_still_count(db):
    assert monitor.update_play_counts([play(100), play(300)]) == []
    hit = monitor.update_play_counts([play(100), play(200), play(300)])      # 200 was delivered late
    assert [t["track"] for t in hit] == ["Somebody Pay Nina"] and counts() == {"1tbsp": 3}
    assert monitor.update_play_counts([play(100), play(200), play(300)]) == []


def test_artist_spellings_share_a_count(db):
    hit = monitor.update_play_counts([play(1), play(2, "1tbsp, Ninajirachi"), play(3)])
    assert len(hit) == 1 and counts() == {"1tbsp": 3}


def test_same_title_by_another_artist_or_on_another_album_stays_apart(db):
    assert monitor.update_play_counts([play(1), play(2, "Someone Else"), play(3, album="Other")]) == []


def test_punctuation_titles_are_not_merged(db):
    assert monitor.update_play_counts([play(1, track="?"), play(1, track="!"), play(2, track="...")]) == []
    conn = monitor.db_connect()
    assert conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0] == 3
    conn.close()


def test_reading_never_starts_before_the_ledger(db):
    start = monitor._get_state_int("counted_since")
    assert start > 0 and monitor.listens_since(start + 60) == start
    later = start + 10 * monitor.LISTEN_LOOKBACK
    assert monitor.listens_since(later) == later - monitor.LISTEN_LOOKBACK
