#!/usr/bin/env python3
"""
Smart album downloader - searches Tidal properly and validates before downloading
"""
import sys
import re
import subprocess
import os
from difflib import SequenceMatcher
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import musiclib as m  # noqa: E402

# Exit codes the callers (monitor, discovery replies) act on.
EXIT_OK, EXIT_FAILED, EXIT_API_ERROR, EXIT_OWNED = 0, 1, 2, 3

TIDDL_PYTHON = os.getenv('TIDDL_PYTHON', str(Path.home() / ".local/share/pipx/venvs/tiddl/bin/python"))
TIDDL_BIN = os.getenv('TIDDL_BINARY', str(Path.home() / ".local/bin/tiddl"))
TIDDL_DOWNLOAD = [TIDDL_PYTHON, str(Path(__file__).resolve().with_name("tiddl_v2.py"))]

def normalize(text):
    if not text:
        return ""
    text = re.sub(r"[^\w\s]", " ", text.lower())
    return re.sub(r"\s+", " ", text).strip()

def similarity(a, b):
    return SequenceMatcher(None, normalize(a), normalize(b)).ratio()


_EDITION_RE = re.compile(r"[\(\[]([^)\]]*)[\)\]]\s*$")


def edition(title):
    """The trailing parenthetical of an album title, normalized.

    'choke enough (Deluxe)' -> 'deluxe';  'choke enough' -> ''.
    """
    match = _EDITION_RE.search((title or "").strip())
    return normalize(match.group(1)) if match else ""


def base_title(title):
    """The album title with its trailing parenthetical removed, normalized."""
    return normalize(_EDITION_RE.sub("", (title or "").strip()))


_NUM_RE = re.compile(r"\d+")
_PREFIX_RE = re.compile(r"^\s*([^:\-–]{1,40}?)\s*[:\-–]\s+(.+)$")


def numbers(title):
    """Numbers in the base title: 'Mahler: Symphony No. 5' -> {'5'}."""
    return set(_NUM_RE.findall(base_title(title)))


def strip_artist_prefix(title, artist):
    """'Mendelssohn: Piano Pieces' -> 'Piano Pieces' when the artist is Felix Mendelssohn.

    Classical releases prefix the composer's name, which made every album by
    that composer look ~60% similar to every other one: 'Mendelssohn: Piano
    Pieces' matched a 154-track 'Mendelssohn - Great Recordings' box.
    """
    match = _PREFIX_RE.match(title or "")
    if not match or not artist:
        return title
    prefix_words = set(normalize(match.group(1)).split())
    if prefix_words and prefix_words <= set(normalize(artist).split()):
        return match.group(2)
    return title


def album_score(candidate, wanted, artist=None):
    """How well a Tidal album title matches the one we asked for, in [0, 1].

    Plain string similarity is not enough: asking for 'choke enough (Deluxe)'
    scored 'choke enough (remixes)' (0.82) above the base album 'choke enough'
    (0.77), purely because 'remixes' shares letters with 'deluxe'. So once the
    base titles agree, decide on the edition instead of on spelling:
    the same edition wins, no edition is an acceptable fallback, and a
    *different* edition is penalised.

    A number in the requested title must appear in the candidate: 'Symphony
    No. 2 (Live)' scored higher than 'Symphony No.5' for 'Mahler: Symphony
    No. 5', and 'Drop 6' is not 'Drop 7'.
    """
    if artist:
        candidate, wanted = strip_artist_prefix(candidate, artist), strip_artist_prefix(wanted, artist)
    if numbers(wanted) - numbers(candidate):
        return 0.0
    score = similarity(candidate, wanted)
    if base_title(candidate) and base_title(candidate) == base_title(wanted):
        want_ed, have_ed = edition(wanted), edition(candidate)
        if want_ed == have_ed:
            score += 0.15
        elif not have_ed:
            score += 0.05          # base album: safe stand-in for a missing edition
        else:
            score -= 0.15          # a different edition is the wrong record
    return max(0.0, min(1.0, score))

class ApiError(Exception):
    """Raised when the Tidal API call fails (auth, network, etc.)"""
    pass

def search_tidal(query):
    """Search Tidal and return structured results. Raises ApiError on auth/network failures."""
    # Raw JSON rather than tiddl's pydantic Search model: one malformed result anywhere
    # (2026-10-18: a video with album.cover = null) failed validation for the whole search,
    # which read as an API error and killed that week's discovery run. Videos and playlists
    # are not requested at all. The query goes in argv, never into the code string.
    code = '''
import sys
from tiddl.api import TidalApi
from tiddl.config import Config

def clean(text):
    return str(text or "").replace("|", "/").replace("\\n", " ")

def first_artist(item):
    artists = item.get("artists") or []
    return clean(artists[0].get("name")) if artists else ""

try:
    config = Config.fromFile()
    api = TidalApi(config.auth.token, config.auth.user_id, config.auth.country_code)
    req = api.session.get(f"{api.URL}/search", expire_after=0, params={
        "countryCode": config.auth.country_code, "query": sys.argv[1],
        "types": "ARTISTS,ALBUMS,TRACKS", "limit": 10})
    if req.status_code != 200:
        raise RuntimeError(f"HTTP {req.status_code}: {req.text[:200]}")
    results = req.json()
except Exception as e:
    print(f"API_ERROR: {e}", file=sys.stderr)
    sys.exit(2)

for artist in ((results.get("artists") or {}).get("items") or [])[:5]:
    print(f"ARTIST|{artist.get('id')}|{clean(artist.get('name'))}")

for album in ((results.get("albums") or {}).get("items") or [])[:10]:
    print(f"ALBUM|{album.get('id')}|{clean(album.get('title'))}|{first_artist(album)}|{album.get('numberOfTracks') or 0}")

for track in ((results.get("tracks") or {}).get("items") or [])[:10]:
    album = track.get("album") or {}
    print(f"TRACK|{track.get('id')}|{clean(track.get('title'))}|{first_artist(track)}|{album.get('id') or ''}|{clean(album.get('title'))}")
'''
    result = subprocess.run([TIDDL_PYTHON, "-c", code, query], capture_output=True, text=True, timeout=90)

    if result.returncode == 2 or "API_ERROR" in result.stderr:
        error_msg = result.stderr.strip()
        if "401" in error_msg or "expired" in error_msg.lower():
            raise ApiError(f"Auth expired: {error_msg[:200]}")
        raise ApiError(f"Tidal API error: {error_msg[:200]}")

    artists = []
    albums = []
    tracks = []
    for line in result.stdout.strip().split("\n"):
        parts = line.split("|")
        if len(parts) >= 3 and parts[0] == "ARTIST":
            artists.append({"id": parts[1], "name": parts[2]})
        elif len(parts) >= 5 and parts[0] == "ALBUM":
            albums.append({
                "id": parts[1],
                "title": parts[2],
                "artist": parts[3],
                "track_count": int(parts[4]) if parts[4].isdigit() else 0
            })
        elif len(parts) >= 6 and parts[0] == "TRACK":
            tracks.append({
                "id": parts[1],
                "title": parts[2],
                "artist": parts[3],
                "album_id": parts[4],
                "album_title": parts[5]
            })
    return artists, albums, tracks

def get_artist_albums(artist_id):
    """Get albums for a specific artist"""
    code = '''
from tiddl.api import TidalApi
from tiddl.config import Config

config = Config.fromFile()
api = TidalApi(config.auth.token, config.auth.user_id, config.auth.country_code)
results = api.getArtistAlbums(''' + str(artist_id) + ''')

for album in results.items[:30]:
    print(f"{album.id}|{album.title}|{album.numberOfTracks}")
'''
    result = subprocess.run([TIDDL_PYTHON, "-c", code], capture_output=True, text=True, timeout=90)

    albums = []
    for line in result.stdout.strip().split("\n"):
        parts = line.split("|")
        if len(parts) >= 3:
            albums.append({
                "id": parts[0],
                "title": parts[1],
                "track_count": int(parts[2]) if parts[2].isdigit() else 0
            })
    return albums

def download_album_by_id(album_id):
    result = subprocess.run([*TIDDL_DOWNLOAD, "url", f"album/{album_id}", "download"],
                          capture_output=True, text=True, timeout=1800)
    return result.returncode == 0, result.stdout + result.stderr

def find_best_album_match(artist_name, album_name, min_tracks=2):
    """Find the best matching album on Tidal"""

    best_match = None
    best_score = 0

    # Strategy 1: Search just artist name - this returns their albums in results
    print(f"Searching for artist: {artist_name}")
    artists, albums, _ = search_tidal(artist_name)

    print(f"  Found {len(albums)} albums in search results")

    for album in albums:
        artist_sim = similarity(album["artist"], artist_name)
        album_sim = album_score(album["title"], album_name, artist_name)
        combined = (artist_sim * 0.4) + (album_sim * 0.6)

        if artist_sim >= 0.5 and album_sim >= 0.5 and album["track_count"] >= min_tracks:
            print(f"  Candidate: {album['artist']} - {album['title']} ({album['track_count']} tracks)")
            print(f"    Artist match: {artist_sim:.0%}, Album match: {album_sim:.0%}")
            if combined > best_score:
                best_score = combined
                best_match = album

    # Strategy 2: Try combined artist+album search
    if not best_match or best_score < 0.7:
        print(f"Trying combined search: {artist_name} {album_name}")
        _, albums, _ = search_tidal(f"{artist_name} {album_name}")

        for album in albums:
            artist_sim = similarity(album["artist"], artist_name)
            album_sim = album_score(album["title"], album_name, artist_name)
            combined = (artist_sim * 0.4) + (album_sim * 0.6)

            if artist_sim >= 0.5 and album_sim >= 0.5 and album["track_count"] >= min_tracks:
                print(f"  Candidate: {album['artist']} - {album['title']} ({album['track_count']} tracks)")
                if combined > best_score:
                    best_score = combined
                    best_match = album

    # Strategy 3: Search album name directly (risky - needs strong artist match)
    if not best_match or best_score < 0.7:
        print(f"Trying album name search: {album_name}")
        _, albums, _ = search_tidal(album_name)

        for album in albums:
            artist_sim = similarity(album["artist"], artist_name)
            album_sim = album_score(album["title"], album_name, artist_name)
            combined = (artist_sim * 0.4) + (album_sim * 0.6)

            # Require higher artist match when searching just album name
            if artist_sim >= 0.7 and album_sim >= 0.6 and album["track_count"] >= min_tracks:
                print(f"  Candidate: {album['artist']} - {album['title']} ({album['track_count']} tracks)")
                if combined > best_score:
                    best_score = combined
                    best_match = album

    # Accept album match only if confidence is high enough
    if best_match and best_score >= 0.75:
        return best_match["id"], best_match["title"], best_match["artist"], best_match["track_count"]

    # Strategy 4: Fallback - search for the track and get its parent album
    # This handles singles where the scrobble source reports the single name as the "album"
    print(f"Trying track search to find parent album: {artist_name} {album_name}")
    _, _, tracks = search_tidal(f"{artist_name} {album_name}")

    for track in tracks:
        artist_sim = similarity(track["artist"], artist_name)
        # A single's album is often the track title + "(Remixer Remix)" suffix —
        # compare against the parenthetical-stripped name too.
        track_sim = max(similarity(track["title"], album_name),
                        similarity(track["title"], base_title(album_name)))
        if artist_sim >= 0.6 and track_sim >= 0.5 and track["album_id"]:
            print(f"  Found track: {track['artist']} - {track['title']} -> album: {track['album_title']}")

            # If the track's parent album meets min_tracks, use it directly
            parent_album_name = track["album_title"]
            parent_sim = similarity(parent_album_name, album_name)

            # Look for a better album by the same artist only if parent is a single/EP
            artists_found, _, _ = search_tidal(track["artist"])
            matching_artist = None
            for a in artists_found:
                if similarity(a["name"], artist_name) >= 0.8:
                    matching_artist = a
                    break

            if matching_artist:
                artist_albums = get_artist_albums(matching_artist["id"])
                # Find albums with names similar to what we're looking for
                # Track count is a tiebreaker, not the selector
                best_alt = None
                best_alt_score = 0
                for a in artist_albums:
                    name_sim = album_score(a["title"], album_name, artist_name)
                    # Only consider albums whose name matches what we're searching for
                    if name_sim >= 0.6 and a["track_count"] >= min_tracks:
                        # Score: name similarity primary, track count bonus secondary
                        score = name_sim + (min(a["track_count"], 20) / 100.0)
                        if score > best_alt_score:
                            best_alt_score = score
                            best_alt = a
                            print(f"    Alt candidate: {a['title']} ({a['track_count']}t, name_sim={name_sim:.0%})")

                if best_alt:
                    print(f"  Best name-matched album: {best_alt['title']} ({best_alt['track_count']} tracks)")
                    return best_alt["id"], best_alt["title"], track["artist"], best_alt["track_count"]

            # Fall back to the track's parent album ONLY if its name actually
            # matches what we searched for. Otherwise we risk downloading an
            # unrelated compilation (e.g. searching "Hey Baby" and grabbing
            # the artist's "At Play" compilation that the single appears on).
            parent_sim = similarity(track["album_title"], album_name)
            if parent_sim >= 0.5:
                print(f"  Falling back to track's parent album: {track['album_title']} (sim={parent_sim:.0%})")
                return track["album_id"], track["album_title"], track["artist"], -1
            print(f"  Rejecting parent album fallback: '{track['album_title']}' vs '{album_name}' (sim={parent_sim:.0%})")

    # A weak match from strategies 1-3 is NOT used. It is how "Mahler: Symphony
    # No. 5" became Symphony No. 2 — a wrong album is worse than no album.
    if best_match:
        print(f"  Rejecting low-confidence match: {best_match['artist']} - {best_match['title']} "
              f"(score {best_score:.0%})")

    return None, None, None, 0

def find_album_any_artist(artist, album, min_tracks=2):
    """find_best_album_match, then once more with only the first artist of a comma-joined name.

    The desktop TIDAL app scrobbles collaborations as '1tbsp, Ninajirachi', which matches no
    album artist. The full name goes first so 'Tyler, The Creator' is never cut short.
    """
    match = find_best_album_match(artist, album, min_tracks)
    first = artist.split(", ")[0].strip()
    if match[0] or not first or first == artist:
        return match
    print(f"Nothing under '{artist}'; retrying with first artist: {first}")
    return find_best_album_match(first, album, min_tracks)


def owned_on_disk(artist, title, track_count):
    """Files already on disk for the album Tidal resolved to, or 0 if it is missing/partial.

    Callers check ownership under the *requested* name (the scrobble source's), which
    misses the same album under another spelling: 'Symphonie Fantastique',
    'Symphonie Fantastique op.14' and 'Berlioz: Symphonie fantastique' all
    resolved to one Tidal album and it was downloaded three times. The folder
    tiddl writes is named after Tidal's title, so check that one too. A
    partial folder (fewer files than Tidal lists) is not owned — downloading
    again fills in the missing tracks.
    """
    on_disk = m.count_audio_files(artist, title)
    if on_disk and (track_count <= 0 or on_disk >= track_count):
        return on_disk
    return 0


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    resolve_only = "--resolve-only" in sys.argv
    if len(args) < 2:
        print("Usage: smart_download.py <artist> <album> [min_tracks] [--resolve-only]")
        sys.exit(EXIT_FAILED)

    artist, album = args[0], args[1]
    min_tracks = int(args[2]) if len(args) > 2 else 2

    print(f"Looking for: {artist} - {album} (min {min_tracks} tracks)")
    print("-" * 50)

    try:
        album_id, found_title, found_artist, track_count = find_album_any_artist(artist, album, min_tracks)
    except ApiError as exc:
        # Propagate auth/API errors cleanly so the parent monitor can detect
        # them via stderr grep instead of relying on traceback output.
        print(f"API_ERROR: {exc}", file=sys.stderr)
        sys.exit(EXIT_API_ERROR)

    if not album_id:
        print(f"ERROR: Could not find matching album for {artist} - {album}")
        sys.exit(EXIT_FAILED)

    print(f"\nBest match: {found_artist} - {found_title} ({track_count} tracks)")
    print(f"Album ID: {album_id}")
    on_disk = owned_on_disk(found_artist, found_title, track_count)
    if on_disk:
        print(f"ALREADY OWNED: {found_artist} - {found_title} ({on_disk} files on disk)")
        sys.exit(EXIT_OWNED)
    if resolve_only:
        sys.exit(EXIT_OK)
    print("-" * 50)
    print("Downloading...")

    success, output = download_album_by_id(album_id)
    print(output)

    sys.exit(EXIT_OK if success else EXIT_FAILED)

if __name__ == "__main__":
    main()
