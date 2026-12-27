"""Playlist repair fixes ordinary playlists and leaves smart ones (not editable) alone."""
import logging
import sqlite3

import library_cleanup
import musiclib as m


def test_smart_playlists_are_skipped(monkeypatch):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE playlist (id TEXT, rules TEXT);
        CREATE TABLE playlist_tracks (id INTEGER, playlist_id TEXT, media_file_id TEXT);
        CREATE TABLE media_file (id TEXT, artist TEXT, album_artist TEXT, title TEXT, missing INTEGER);
        INSERT INTO playlist VALUES ('a-smart', '{"all":[]}'), ('b-plain', NULL), ('c-plain', '');
        INSERT INTO media_file VALUES ('gone', 'A', 'A', 'Song', 1), ('here', 'A', 'A', 'Song', 0);
        INSERT INTO playlist_tracks VALUES (1, 'a-smart', 'gone'), (1, 'b-plain', 'gone'), (1, 'c-plain', 'gone');
    """)
    edits = []

    class Subsonic:
        def __init__(self, client):
            pass

        def call(self, endpoint, params):
            edits.append((params["playlistId"], params["songId"]))

    monkeypatch.setattr(m, "navidrome_sql", lambda q: [dict(r) for r in db.execute(q)])
    monkeypatch.setattr(m, "Subsonic", Subsonic)
    assert library_cleanup.repair_playlists(logging.Logger("test")) == 2
    assert edits == [("b-plain", ["here"]), ("c-plain", ["here"])]
