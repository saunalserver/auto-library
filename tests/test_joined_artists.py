"""Comma-joined artists (desktop TIDAL app) fall back to the first artist; real comma names do not."""
import smart_download as sd

HIT = ("1", "Album", "Artist", 10)
MISS = (None, None, None, 0)


def run(monkeypatch, artist, known):
    asked = []

    def fake(name, album, min_tracks=2):
        asked.append(name)
        return HIT if name in known else MISS

    monkeypatch.setattr(sd, "find_best_album_match", fake)
    return sd.find_album_any_artist(artist, "Album"), asked


def test_joined_name_falls_back_to_first_artist(monkeypatch):
    assert run(monkeypatch, "1tbsp, Ninajirachi", {"1tbsp"}) == (HIT, ["1tbsp, Ninajirachi", "1tbsp"])


def test_real_comma_name_is_not_cut(monkeypatch):
    assert run(monkeypatch, "Tyler, The Creator", {"Tyler, The Creator", "Tyler"}) == (HIT, ["Tyler, The Creator"])


def test_single_artist_is_searched_once(monkeypatch):
    assert run(monkeypatch, "Grimes", set()) == (MISS, ["Grimes"])
