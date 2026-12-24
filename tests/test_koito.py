"""Koito reads, similar artists (Navidrome -> ListenBrainz Labs) and Deezer albums — all offline.

The Koito payload shapes are copied from a live v0.3.2 server: /listens pages carry
{items, total_record_count, items_per_page, has_next_page, current_page} and each listen is
{time: RFC 3339 UTC, track: {id, title, artists[{id, name}]}} with no album — hence the
/track/{id} and /album/{id} lookups.
"""
import io
import json
import urllib.error

import musiclib as m

KOITO = "http://127.0.0.1:4110/apis/web/v1"


class Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def serve(routes, monkeypatch):
    """Answer urllib by URL prefix. A body is JSON-encoded; an int >= 400 raises that HTTP error; a callable
    gets the Request and returns either. Returns the list of Requests seen."""
    calls = []

    def urlopen(req, timeout):
        calls.append(req)
        for prefix, body in routes.items():
            if req.full_url.startswith(prefix):
                data = body(req) if callable(body) else body
                if isinstance(data, int) and data >= 400:
                    raise urllib.error.HTTPError(req.full_url, data, "err", {}, io.BytesIO(b'{"error":"x"}'))
                return Resp(data if isinstance(data, bytes) else json.dumps(data).encode())
        raise AssertionError(f"unexpected request {req.full_url}")

    monkeypatch.setattr(m.urllib.request, "urlopen", urlopen)
    return calls


def page(items, has_next, number=1):
    return {"items": items, "total_record_count": 99, "items_per_page": 500, "has_next_page": has_next,
            "current_page": number}


def listen(track_id, title, time, artists):
    return {"time": time, "track": {"id": track_id, "title": title, "artists": [{"id": 1, "name": a} for a in artists]}}


LISTENS_P1 = page([listen(390, "Track One", "2026-12-22T01:13:20Z", ["Artist A"]),
                   listen(381, "Track Two", "2026-12-21T23:00:00Z", ["Artist B • Artist C", "Artist C"]),
                   listen(390, "Track One", "2026-12-20T13:56:46Z", ["Artist A"])], True)
LISTENS_P2 = page([listen(7, "Track Three", "2026-12-19T10:00:00Z", ["Artist D"])], False, 2)
TRACKS = {f"{KOITO}/track/390": {"id": 390, "album_id": 192}, f"{KOITO}/track/381": {"id": 381, "album_id": 191},
          f"{KOITO}/track/7": 404}
ALBUMS = {f"{KOITO}/album/192": {"id": 192, "title": "Album One"}, f"{KOITO}/album/191": {"id": 191, "title": "Album Two"}}
TOP_A1 = {"items": [{"item": {"id": 1, "name": "Artist A"}, "rank": 1}, {"item": {"id": 2, "name": "Artist B"}, "rank": 2}],
          "total_record_count": 3, "items_per_page": 2, "has_next_page": True, "current_page": 1}
TOP_A2 = {"items": [{"item": {"id": 3, "name": "Artist C"}, "rank": 3}],
          "total_record_count": 3, "items_per_page": 2, "has_next_page": False, "current_page": 2}


class Log:
    def __init__(self):
        self.lines = []

    def error(self, msg, *args):
        self.lines.append(msg % args if args else msg)

    warning = error


def with_key(monkeypatch, tmp_path, text="s3cret\n"):
    key = tmp_path / "koito.key"
    key.write_text(text)
    monkeypatch.setattr(m, "KOITO_API_KEY_FILE", str(key))
    return key


# --- koito_listens -------------------------------------------------------------------------
def test_listens_follow_every_page_and_resolve_the_album(monkeypatch, tmp_path):
    with_key(monkeypatch, tmp_path)
    calls = serve({f"{KOITO}/listens?from=100&limit=500&page=1": LISTENS_P1,
                   f"{KOITO}/listens?from=100&limit=500&page=2": LISTENS_P2, **TRACKS, **ALBUMS}, monkeypatch)
    got = m.koito_listens(100)
    assert [(s["artist"], s["track"], s["album"], s["timestamp"]) for s in got] == [
        ("Artist A", "Track One", "Album One", 1797902000),
        ("Artist B • Artist C", "Track Two", "Album Two", 1797894000),
        ("Artist A", "Track One", "Album One", 1797775006),
        ("Artist D", "Track Three", "", 1797674400),       # track deleted meanwhile (404): listen kept, no album
    ]
    urls = [c.full_url for c in calls]
    assert urls.count(f"{KOITO}/track/390") == 1 and urls.count(f"{KOITO}/album/192") == 1   # cached within the call
    assert all(c.get_header("Authorization") == "Token s3cret" for c in calls)


def test_listens_are_none_when_a_page_fails(monkeypatch, tmp_path):
    with_key(monkeypatch, tmp_path)
    serve({f"{KOITO}/listens?from=100&limit=500&page=1": LISTENS_P1,
           f"{KOITO}/listens?from=100&limit=500&page=2": 503, **TRACKS, **ALBUMS}, monkeypatch)
    log = Log()
    assert m.koito_listens(100, log) is None          # never a partial list: the cursor would skip the rest
    assert log.lines and "503" in log.lines[0]


def test_listens_need_no_lookups_when_nothing_was_played(monkeypatch, tmp_path):
    with_key(monkeypatch, tmp_path)
    calls = serve({f"{KOITO}/listens?from=100&limit=500&page=1": page([], False)}, monkeypatch)
    assert m.koito_listens(100) == [] and len(calls) == 1


def test_unreadable_key_file_is_a_failure_not_an_empty_history(monkeypatch, tmp_path):
    monkeypatch.setattr(m, "KOITO_API_KEY_FILE", str(tmp_path / "missing.key"))
    log = Log()
    assert m.koito_listens(0, log) is None
    assert "missing.key" in log.lines[0]


# --- koito_top ------------------------------------------------------------------------------
def test_top_follows_pages_up_to_the_limit(monkeypatch, tmp_path):
    with_key(monkeypatch, tmp_path)
    calls = serve({f"{KOITO}/top/artists?period=week&limit=3&page=1": TOP_A1,
                   f"{KOITO}/top/artists?period=week&limit=3&page=2": TOP_A2}, monkeypatch)
    assert [a["name"] for a in m.koito_top("artists", "week", 3)] == ["Artist A", "Artist B", "Artist C"]
    assert len(calls) == 2 and calls[0].get_header("Authorization") == "Token s3cret"


def test_top_tells_failed_from_empty(monkeypatch, tmp_path):
    with_key(monkeypatch, tmp_path)
    serve({f"{KOITO}/top/albums?period=week&limit=5&page=1": 401}, monkeypatch)
    assert m.koito_top("albums", "week", 5, Log()) is None
    serve({f"{KOITO}/top/tracks?period=all_time&limit=5&page=1": page([], False)}, monkeypatch)
    assert m.koito_top("tracks", "all_time", 5) == []


# --- similar artists ------------------------------------------------------------------------
class FakeSubsonic:
    def __init__(self, found, similar, mbz=""):
        self.found, self.similar, self.calls = found, similar, []
        if found:
            found[0]["musicBrainzId"] = mbz          # Navidrome returns the library's MBID on the search hit

    def call(self, endpoint, params=None):
        self.calls.append((endpoint, params))
        if endpoint == "search3":
            return {"searchResult3": {"artist": self.found}}
        assert endpoint == "getArtistInfo2" and params["includeNotPresent"] is True
        return {"artistInfo2": {"similarArtist": [{"name": n} for n in self.similar]}}


def test_similar_artists_come_from_navidrome(monkeypatch, tmp_path):
    sub = FakeSubsonic([{"id": "x", "name": "Artist A Trio"}, {"id": "y", "name": "artist a"}], list("abcdefgh"))
    monkeypatch.setattr(m, "Subsonic", lambda: sub)
    calls = serve({}, monkeypatch)                           # any web call would be an unexpected request
    assert m.similar_artists("Artist A", 6) == list("abcdef")
    assert sub.calls[1][1] == {"id": "y", "count": 6, "includeNotPresent": True}   # exact-name hit, not the ranking's first
    assert calls == []


def test_similar_artists_fall_back_to_listenbrainz_by_mbid(monkeypatch, tmp_path):
    sub = FakeSubsonic([], [])                                # not in the library at all
    monkeypatch.setattr(m, "Subsonic", lambda: sub)
    mb = "https://musicbrainz.org/ws/2/artist?query=Artist%20A&fmt=json&limit=5"
    labs = f"{m.LBZ_SIMILAR_URL}?artist_mbids=mbid-1&algorithm={m.LBZ_SIMILAR_ALGO}"
    calls = serve({mb: {"artists": [{"id": "other", "name": "Artist A Band"}, {"id": "mbid-1", "name": "artist a"}]},
                   labs: [{"artist_mbid": "x", "name": "Artist X"}, {"artist_mbid": "y", "name": "Artist Y"},
                          {"artist_mbid": "z", "name": "Artist Z"}]}, monkeypatch)
    monkeypatch.setattr(m, "_mb_last_request", 1_000_000.0)
    slept = []
    monkeypatch.setattr(m.time, "sleep", slept.append)
    assert m.similar_artists("Artist A", 2) == ["Artist X", "Artist Y"]
    assert slept == []                                        # last MusicBrainz call was long ago: no wait
    assert calls[0].get_header("User-agent") == m.HTTP_UA and calls[1].full_url == labs


def test_similar_artists_wait_their_turn_at_musicbrainz(monkeypatch, tmp_path):
    monkeypatch.setattr(m, "Subsonic", lambda: FakeSubsonic([], []))
    serve({"https://musicbrainz.org/ws/2/artist?query=Artist%20A&fmt=json&limit=5": {"artists": []}}, monkeypatch)
    monkeypatch.setattr(m, "_mb_last_request", m.time.time())   # called a moment ago
    slept = []
    monkeypatch.setattr(m.time, "sleep", lambda s: slept.append(round(s, 1)))
    assert m.similar_artists("Artist A") == [] and 0.5 <= slept[0] <= 1.0


def test_musicbrainz_busy_gets_one_retry(monkeypatch, tmp_path):
    """MusicBrainz sheds load with 503 "try again later" (seen on most calls on 2026-12-24)."""
    monkeypatch.setattr(m, "Subsonic", lambda: FakeSubsonic([], []))
    answers = iter([503, {"artists": [{"id": "mbid-1", "name": "Artist A"}]}])
    calls = serve({"https://musicbrainz.org/ws/2/artist": lambda req: next(answers),
                   f"{m.LBZ_SIMILAR_URL}?artist_mbids=mbid-1&algorithm={m.LBZ_SIMILAR_ALGO}": [{"name": "Artist X"}]},
                  monkeypatch)
    monkeypatch.setattr(m, "_mb_last_request", 0.0)
    slept = []
    monkeypatch.setattr(m.time, "sleep", lambda s: slept.append(round(s, 1)))
    assert m.similar_artists("Artist A") == ["Artist X"]
    assert len(calls) == 3 and 0.9 <= slept[0] <= 1.0          # 503, a second later the same lookup again, then Labs


def test_similar_artists_use_the_library_mbid_when_navidrome_has_none(monkeypatch, tmp_path):
    sub = FakeSubsonic([{"id": "x", "name": "Artist A"}], [], mbz="mbid-from-tags")
    monkeypatch.setattr(m, "Subsonic", lambda: sub)
    calls = serve({f"{m.LBZ_SIMILAR_URL}?artist_mbids=mbid-from-tags&algorithm={m.LBZ_SIMILAR_ALGO}":
                   [{"name": "Artist X"}]}, monkeypatch)
    assert m.similar_artists("Artist A") == ["Artist X"] and len(calls) == 1   # no MusicBrainz lookup


def test_similar_artists_survive_everything_being_down(monkeypatch, tmp_path):
    class Down:
        def call(self, *a, **k):
            raise m.SubsonicError("search3: down")

    monkeypatch.setattr(m, "Subsonic", Down)
    serve({"https://musicbrainz.org/ws/2/artist": 503}, monkeypatch)
    monkeypatch.setattr(m.time, "sleep", lambda s: None)
    log = Log()
    assert m.similar_artists("Artist A", 8, log) == []
    assert len(log.lines) == 2


# --- artist albums (Deezer) -----------------------------------------------------------------
def test_artist_albums_keep_albums_and_eps_only(monkeypatch, tmp_path):
    dz = "https://api.deezer.com"
    calls = serve({f"{dz}/search/artist?q=Artist%20A": {"data": [{"id": 9, "name": "Artist A Trio"}, {"id": 5, "name": "artist a"}]},
                   f"{dz}/artist/5/albums?limit=30": {"data": [
                       {"id": 1, "title": "LP One", "type": "album"}, {"id": 2, "title": "Single", "type": "single"},
                       {"id": 3, "title": "EP", "type": "ep"}, {"id": 4, "title": "Hits", "type": "compile"},
                       {"id": 5, "type": "album"}]}}, monkeypatch)
    assert m.artist_albums("Artist A") == ["LP One", "EP"]
    assert calls[1].full_url == f"{dz}/artist/5/albums?limit=30"   # the exact-name hit, not the first result


def test_artist_albums_are_empty_for_an_unknown_artist_or_a_dead_deezer(monkeypatch, tmp_path):
    dz = "https://api.deezer.com"
    serve({f"{dz}/search/artist?q=Nobody": {"data": [], "total": 0}}, monkeypatch)
    assert m.artist_albums("Nobody") == []
    serve({f"{dz}/search/artist?q=Artist%20A": 500}, monkeypatch)
    log = Log()
    assert m.artist_albums("Artist A", 30, log) == [] and log.lines
