"""Shared helpers for the auto-library automations.

Everything that more than one automation needs lives here so behaviour is
consistent: config from .env, rotating log files, ntfy, the Subsonic API
(token auth, never the plaintext password in a URL), the Koito listening history,
Navidrome's SQLite DB, the tiddl token, and the "is the music drive actually there?" guard.

Import from project root or automations/ — both add PROJECT_ROOT to sys.path.
"""
from __future__ import annotations

import hashlib
import json
import logging
import logging.handlers
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

PROJECT_ROOT = Path(__file__).resolve().parent

try:
    from dotenv import load_dotenv
    load_dotenv(PROJECT_ROOT / ".env")
except ImportError:  # dotenv is optional; .env may already be in the environment
    pass

# Allow ~ in path settings: subprocess and Path() do not expand it.
for _key in ("MUSIC_ROOT", "LIBRARY_MOUNT", "MONITOR_DB", "LOG_DIR",
             "TIDDL_BINARY", "TIDDL_PYTHON", "TIDDL_CONFIG", "KOITO_API_KEY_FILE"):
    if os.environ.get(_key, "").startswith("~"):
        os.environ[_key] = os.path.expanduser(os.environ[_key])

# --- configuration (env overrides, sane defaults) --------------------------
MUSIC_ROOT = Path(os.getenv("MUSIC_ROOT", "/mnt/photos/flac_music"))
# The drive MUSIC_ROOT lives on; must be a mountpoint or every automation skips its run.
# Set LIBRARY_MOUNT= (empty) if the library is not on its own drive.
_mount = os.getenv("LIBRARY_MOUNT", "/mnt/photos")
LIBRARY_MOUNT: Optional[Path] = Path(_mount) if _mount else None
# Trash and download staging sit beside the library (same filesystem: moves are instant).
LIBRARY_DRIVE = LIBRARY_MOUNT or MUSIC_ROOT.parent
DB_PATH = Path(os.getenv("MONITOR_DB", str(PROJECT_ROOT / "database" / "monitor.db")))
LOG_DIR = Path(os.getenv("LOG_DIR", str(PROJECT_ROOT / "logs")))
NTFY_URL = os.getenv("NTFY_URL", "http://localhost:8093/music")
NTFY_DEDUP_URL = os.getenv("NTFY_DEDUP_URL", NTFY_URL + "-dedup")


def _ntfy_auth_header() -> Optional[str]:
    """Bearer token for ntfy: NTFY_TOKEN, else ~/.config/ntfy-token, else none (open server)."""
    tok = os.getenv("NTFY_TOKEN", "")
    if not tok:
        try:
            tok = open(os.path.expanduser("~/.config/ntfy-token")).read().strip()
        except OSError:
            return None
    return f"Bearer {tok}" if tok else None
SUBSONIC_URL = os.getenv("SUBSONIC_URL", "http://localhost:4534").rstrip("/")
SUBSONIC_USER = os.getenv("SUBSONIC_USER", "")
SUBSONIC_PASS = os.getenv("SUBSONIC_PASS", "")
NAVIDROME_CONTAINER = os.getenv("NAVIDROME_CONTAINER", "navidrome")
NAVIDROME_DB = os.getenv("NAVIDROME_DB", "/data/navidrome.db")
TIDDL_BIN = os.getenv("TIDDL_BINARY", str(Path.home() / ".local" / "bin" / "tiddl"))
TIDDL_PYTHON = os.getenv("TIDDL_PYTHON", str(Path.home() / ".local/share/pipx/venvs/tiddl/bin/python"))
TIDDL_CONFIG = Path(os.getenv("TIDDL_CONFIG", str(Path.home() / "tiddl.json")))
# Downloads go through tiddl_v2.py (tiddl + FLAC from Tidal's v2 manifests instead of AAC).
TIDDL_DOWNLOAD = [TIDDL_PYTHON, str(Path(__file__).resolve().with_name("tiddl_v2.py"))]
# Listening history comes from Koito (self-hosted, http://127.0.0.1:4110). Navidrome scrobbles to it and,
# in parallel, to Last.fm — which is a write-only mirror since its read API went Pro-only on 2026-12-01.
KOITO_URL = os.getenv("KOITO_URL", "http://127.0.0.1:4110").rstrip("/")
# The API key is never in .env: it is read from this file (mode 600) at call time.
KOITO_API_KEY_FILE = os.getenv("KOITO_API_KEY_FILE", "")

AUDIO_EXTS = {".flac", ".m4a", ".mp3", ".opus", ".ogg"}

LOG_MAX_BYTES = 2 * 1024 * 1024
LOG_BACKUPS = 3


# --- logging ----------------------------------------------------------------
def setup_logger(name: str, filename: Optional[str] = None, level: int = logging.INFO) -> logging.Logger:
    """Logger that writes to logs/<filename> (rotating, 2 MB x 3) and stdout.

    Under systemd stdout goes to the journal, so `journalctl --user -u NAME`
    and the file both work, and nothing is written twice.
    """
    logger = logging.getLogger(name)
    logger.handlers.clear()
    logger.setLevel(level)
    logger.propagate = False
    fmt = logging.Formatter("[%(asctime)s] %(levelname)s: %(message)s", "%Y-%m-%d %H:%M:%S")
    if filename:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(
            LOG_DIR / filename, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS, encoding="utf-8",
        )
        fh.setFormatter(fmt)
        logger.addHandler(fh)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    logger.addHandler(sh)
    return logger


# --- ntfy -------------------------------------------------------------------
def notify(title: str, message: str, tags: str = "musical_note", priority: str = "default",
           url: Optional[str] = None, logger: Optional[logging.Logger] = None) -> bool:
    """POST a notification to ntfy. Never raises.

    Suppressed under pytest: tests exercise the download path and were
    pushing real "Duplicate Downloaded" alerts to the phone on every run.
    """
    if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("MUSICLIB_NO_NOTIFY"):
        return False
    try:
        req = urllib.request.Request((url or NTFY_URL), data=message.encode("utf-8"), method="POST")
        _auth = _ntfy_auth_header()
        if _auth:
            req.add_header("Authorization", _auth)
        req.add_header("Title", title)
        req.add_header("Tags", tags)
        req.add_header("Priority", priority)
        urllib.request.urlopen(req, timeout=10)
        return True
    except Exception as exc:  # noqa: BLE001 — notifications must never break a run
        if logger:
            logger.warning("ntfy failed: %s", exc)
        return False


# --- music drive guard --------------------------------------------------------
def library_available() -> bool:
    """True only if the music drive is mounted and MUSIC_ROOT is readable and non-empty.

    The library lives on a USB drive that has dropped off the bus before. When
    that happens the mountpoint still exists (an empty directory on the root
    disk), so a naive `exists()` check passes and downloads would vanish into
    the shadow directory. Checking the mount and a real directory listing
    catches both the unmounted and the I/O-error cases.
    """
    try:
        if LIBRARY_MOUNT and not os.path.ismount(LIBRARY_MOUNT):
            return False
        if not MUSIC_ROOT.is_dir():
            return False
        with os.scandir(MUSIC_ROOT) as it:
            return any(True for _ in it)
    except OSError:
        return False


def ensure_library(logger: logging.Logger, what: str = "automation") -> bool:
    """Log + notify (at most once per 6 h across all automations) when the drive is missing."""
    if library_available():
        return True
    logger.error("Music library unavailable: %s is not mounted or unreadable — aborting %s", MUSIC_ROOT, what)
    try:
        conn = db_connect()
        last = float(get_state(conn, "last_library_alert") or 0)
        if time.time() - last > 6 * 3600:
            notify("Music drive missing", f"{MUSIC_ROOT} is not mounted/readable. Skipped: {what}.",
                   "warning,floppy_disk", "high", logger=logger)
            set_state(conn, "last_library_alert", str(int(time.time())))
        conn.close()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not record library alert: %s", exc)
    return False


# --- monitor.db helpers ---------------------------------------------------------
def db_connect(path: Optional[Path] = None) -> sqlite3.Connection:
    p = Path(path) if path else DB_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(p, timeout=60)
    conn.row_factory = sqlite3.Row
    # WAL: readers never block the writer and several automations (monitor,
    # lyrics, dedup scan) can share the DB without "database is locked".
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.OperationalError:
        pass
    conn.execute("CREATE TABLE IF NOT EXISTS daemon_state (key TEXT PRIMARY KEY, value TEXT)")
    return conn


def get_state(conn: sqlite3.Connection, key: str) -> Optional[str]:
    row = conn.execute("SELECT value FROM daemon_state WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def set_state(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT OR REPLACE INTO daemon_state (key, value) VALUES (?, ?)", (key, value))
    conn.commit()


# --- Navidrome (direct SQLite, read-only use) -------------------------------------
def navidrome_sql(sql: str, timeout: int = 60) -> list[dict]:
    """Run a read-only query against Navidrome's DB inside the container.

    Uses `sqlite3 -json` so titles containing '|' or quotes can't corrupt
    the parse (the old shell scripts split on '|').
    """
    cmd = ["docker", "exec", NAVIDROME_CONTAINER, "sqlite3", "-json", NAVIDROME_DB, sql]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if result.returncode != 0:
        raise RuntimeError(f"navidrome sqlite3 failed ({result.returncode}): {result.stderr.strip()[:200]}")
    out = result.stdout.strip()
    return json.loads(out) if out else []


# --- Subsonic API ------------------------------------------------------------------
class SubsonicError(RuntimeError):
    pass


class Subsonic:
    """Minimal Subsonic client for Navidrome using salted-token auth."""

    def __init__(self, url: str = SUBSONIC_URL, user: str = SUBSONIC_USER, password: str = SUBSONIC_PASS,
                 client: str = "auto-library", timeout: int = 15):
        self.url = url.rstrip("/")
        self.user = user
        self.password = password
        self.client = client
        self.timeout = timeout

    def _auth_params(self) -> dict:
        salt = secrets.token_hex(8)
        token = hashlib.md5((self.password + salt).encode("utf-8")).hexdigest()
        return {"u": self.user, "t": token, "s": salt, "v": "1.16.1", "c": self.client, "f": "json"}

    def call(self, endpoint: str, params: Optional[dict] = None) -> dict:
        query = dict(params or {})
        query.update(self._auth_params())
        url = f"{self.url}/rest/{endpoint}?{urllib.parse.urlencode(query, doseq=True)}"
        with urllib.request.urlopen(url, timeout=self.timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        body = data.get("subsonic-response", {})
        if body.get("status") != "ok":
            err = body.get("error", {})
            raise SubsonicError(f"{endpoint}: {err.get('message', 'unknown error')} (code {err.get('code')})")
        return body

    def ping(self) -> bool:
        try:
            self.call("ping")
            return True
        except Exception:
            return False

    def search_songs(self, query: str, count: int = 5) -> list[dict]:
        body = self.call("search3", {"query": query, "artistCount": 0, "albumCount": 0, "songCount": count})
        return body.get("searchResult3", {}).get("song", []) or []

    def get_playlists(self) -> list[dict]:
        return self.call("getPlaylists").get("playlists", {}).get("playlist", []) or []

    def find_playlists(self, name: str) -> list[dict]:
        return [p for p in self.get_playlists() if p.get("name") == name]

    def create_playlist(self, name: str, song_ids: Iterable[str]) -> Optional[str]:
        body = self.call("createPlaylist", {"name": name, "songId": list(song_ids)})
        return (body.get("playlist") or {}).get("id")

    def delete_playlist(self, playlist_id: str) -> None:
        self.call("deletePlaylist", {"id": playlist_id})

    def replace_playlist(self, name: str, song_ids: Iterable[str]) -> Optional[str]:
        """Create `name` with `song_ids`, deleting any existing playlist(s) of that name first."""
        for p in self.find_playlists(name):
            self.delete_playlist(p["id"])
        return self.create_playlist(name, song_ids)

    def start_scan(self) -> None:
        self.call("startScan")

    def scanning(self) -> bool:
        body = self.call("getScanStatus")
        return bool(body.get("scanStatus", {}).get("scanning", False))

    def rescan(self, logger: Optional[logging.Logger] = None, max_wait: int = 180) -> bool:
        """Trigger a scan and wait (bounded) for it to finish. Never raises."""
        try:
            self.start_scan()
        except Exception as exc:  # noqa: BLE001
            if logger:
                logger.warning("Navidrome rescan could not be started: %s", exc)
            return False
        start = time.time()
        while time.time() - start < max_wait:
            time.sleep(5)
            try:
                if not self.scanning():
                    if logger:
                        logger.info("Navidrome scan complete (%ds)", int(time.time() - start))
                    return True
            except Exception:  # noqa: BLE001
                pass
        if logger:
            logger.warning("Navidrome scan still running after %ds; continuing", max_wait)
        return False


# --- Koito: listening history and period top lists (both /apis/web/v1) -------------------
KOITO_PAGE = 500   # Koito's maximum items_per_page (anything larger falls back to its default, 100)


def _get_json(url: str, headers: Optional[dict] = None, timeout: int = 15):
    """GET and parse JSON. Raises on any HTTP, network or parse problem; the helpers below decide what
    a failure means for their callers."""
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _koito_headers() -> dict:
    """`Authorization: Token <key>` — the key lives in KOITO_API_KEY_FILE (mode 600), read at call time."""
    try:
        key = Path(KOITO_API_KEY_FILE).expanduser().read_text().strip()
    except OSError as exc:
        raise RuntimeError(f"Koito API key file unreadable: {KOITO_API_KEY_FILE} ({exc})") from exc
    return {"Authorization": f"Token {key}"}


def koito_listens(since_unix: int, logger: Optional[logging.Logger] = None) -> Optional[list[dict]]:
    """Every listen at or after `since_unix` (all pages, newest first) as
    [{artist, track, album, timestamp}], i.e. what Last.fm's user.getrecenttracks used to give.

    None when Koito could not be read — the monitor keeps its cursor then — and [] when nothing
    was played. /listens carries no album, so each track not yet seen this call costs two
    lookups (/track/{id} -> album_id, /album/{id} -> title).
    """
    base, albums, seen, out, page = f"{KOITO_URL}/apis/web/v1", {}, {}, [], 1

    def album_of(track_id: int, headers: dict) -> str:
        try:
            album_id = _get_json(f"{base}/track/{track_id}", headers).get("album_id") or 0
            if album_id and album_id not in albums:
                albums[album_id] = _get_json(f"{base}/album/{album_id}", headers).get("title") or ""
        except urllib.error.HTTPError as exc:
            if exc.code != 404:   # a listen whose track (or its album) has since been deleted: no album
                raise
            album_id = 0
        return albums.get(album_id, "")

    try:
        headers = _koito_headers()
        while True:
            data = _get_json(f"{base}/listens?from={int(since_unix)}&limit={KOITO_PAGE}&page={page}", headers)
            for item in data.get("items") or []:
                track = item.get("track") or {}
                tid = track["id"]
                if tid not in seen:
                    seen[tid] = album_of(tid, headers)
                artists = track.get("artists") or []
                out.append({"artist": artists[0].get("name", "") if artists else "",
                            "track": track.get("title", ""), "album": seen[tid],
                            "timestamp": int(datetime.fromisoformat(item["time"].replace("Z", "+00:00")).timestamp())})
            if not data.get("has_next_page"):
                break
            page += 1
        return out
    except Exception as exc:  # noqa: BLE001 — never let a failure look like "nothing was played"
        if logger:
            logger.error("Koito listens since %s unavailable: %s", since_unix, exc)
        return None


def koito_top(kind: str, period: str = "week", limit: int = 10,
              logger: Optional[logging.Logger] = None) -> Optional[list[dict]]:
    """Koito's top `kind` (artists | albums | tracks) over a rolling `period` (day | week | month | year |
    all_time): Koito's item dicts (artists carry `name`, albums and tracks `title`), best first.
    None when Koito could not be read; [] when there is nothing for the period."""
    try:
        headers, out, page = _koito_headers(), [], 1
        while len(out) < limit:
            data = _get_json(f"{KOITO_URL}/apis/web/v1/top/{kind}?period={period}"
                             f"&limit={min(limit, KOITO_PAGE)}&page={page}", headers)
            out += [(i.get("item") or {}) for i in data.get("items") or []]
            if not data.get("has_next_page"):
                break
            page += 1
        return out[:limit]
    except Exception as exc:  # noqa: BLE001
        if logger:
            logger.error("Koito top %s (%s) unavailable: %s", kind, period, exc)
        return None


# --- similar artists and top albums: Navidrome (Deezer behind it), ListenBrainz Labs, Deezer -------
# These replaced Last.fm's artist.getsimilar / artist.gettopalbums (read API Pro-only since 2026-12-01).
HTTP_UA = "auto-library/2.0 (https://github.com/saunalserver/auto-library)"   # MusicBrainz wants a contact
DEEZER_API = "https://api.deezer.com"
LBZ_SIMILAR_URL = "https://labs.api.listenbrainz.org/similar-artists/json"
LBZ_SIMILAR_ALGO = "session_based_days_7500_session_300_contribution_5_threshold_10_limit_100_filter_True_skip_30"
_mb_last_request = 0.0


def _best_name_hit(hits: list[dict], name: str) -> Optional[dict]:
    """The search hit named exactly like `name` (case-insensitive), else the first one: the ranking's guess."""
    lower = name.casefold()
    return next((h for h in hits if (h.get("name") or "").casefold() == lower), hits[0] if hits else None)


def _musicbrainz_artist_mbid(artist: str) -> str:
    """'' when MusicBrainz has no such artist. It allows one request per second per client, and when it is
    busy it answers 503 "try again later" — hence the single retry a second later."""
    global _mb_last_request
    url = f"https://musicbrainz.org/ws/2/artist?query={urllib.parse.quote(artist)}&fmt=json&limit=5"
    for attempt in range(2):
        wait = 1.0 - (time.time() - _mb_last_request)
        if wait > 0:
            time.sleep(wait)
        _mb_last_request = time.time()
        try:
            hits = _get_json(url, {"User-Agent": HTTP_UA}).get("artists") or []
            break
        except urllib.error.HTTPError as exc:
            if exc.code != 503 or attempt:
                raise
    return (_best_name_hit(hits, artist) or {}).get("id") or ""


def _navidrome_similar_artists(artist: str, limit: int) -> tuple[list[str], str]:
    """(similar artist names from getArtistInfo2, the artist's MusicBrainz id as Navidrome knows it)."""
    sub = Subsonic()
    found = sub.call("search3", {"query": artist, "artistCount": 5, "albumCount": 0, "songCount": 0}) \
        .get("searchResult3", {}).get("artist") or []
    match = _best_name_hit(found, artist)
    if not match:
        return [], ""
    info = sub.call("getArtistInfo2", {"id": match["id"], "count": limit, "includeNotPresent": True}) \
        .get("artistInfo2", {})
    names = [a["name"] for a in info.get("similarArtist") or [] if a.get("name")]
    return names, match.get("musicBrainzId") or info.get("musicBrainzId") or ""


def similar_artists(artist: str, limit: int = 8, logger: Optional[logging.Logger] = None) -> list[str]:
    """Artists like `artist`, by name: Navidrome's getArtistInfo2 (its metadata agents, Deezer by default);
    when that has nothing — typically the artist is not in the library — ListenBrainz Labs via the
    MusicBrainz id. [] when neither knows."""
    try:
        names, mbid = _navidrome_similar_artists(artist, limit)
    except Exception as exc:  # noqa: BLE001
        names, mbid = [], ""
        if logger:
            logger.warning("Navidrome similar artists for %r failed: %s", artist, exc)
    if names:
        return names[:limit]
    try:
        hits = _get_json(f"{LBZ_SIMILAR_URL}?artist_mbids={mbid or _musicbrainz_artist_mbid(artist)}"
                         f"&algorithm={LBZ_SIMILAR_ALGO}", {"User-Agent": HTTP_UA})
    except Exception as exc:  # noqa: BLE001
        if logger:
            logger.warning("ListenBrainz similar artists for %r failed: %s", artist, exc)
        return []
    return [a["name"] for a in hits if a.get("name")][:limit]


def artist_albums(artist: str, limit: int = 30, logger: Optional[logging.Logger] = None) -> list[str]:
    """The artist's albums and EPs in Deezer's order (keyless). [] if Deezer has no such artist."""
    try:
        headers = {"User-Agent": HTTP_UA}
        hits = _get_json(f"{DEEZER_API}/search/artist?q={urllib.parse.quote(artist)}", headers).get("data") or []
        match = _best_name_hit(hits, artist)
        if not match:
            return []
        albums = _get_json(f"{DEEZER_API}/artist/{match['id']}/albums?limit={limit}", headers).get("data") or []
    except Exception as exc:  # noqa: BLE001
        if logger:
            logger.warning("Deezer albums for %r failed: %s", artist, exc)
        return []
    return [a["title"] for a in albums if a.get("title") and a.get("type") in ("album", "ep")]


# --- tiddl / Tidal auth ------------------------------------------------------------------
def tidal_token_expiry() -> Optional[int]:
    try:
        cfg = json.loads(TIDDL_CONFIG.read_text())
        return int(cfg.get("auth", {}).get("expires") or 0) or None
    except Exception:  # noqa: BLE001
        return None


def tidal_refresh_token(logger: Optional[logging.Logger] = None) -> bool:
    try:
        result = subprocess.run([TIDDL_BIN, "auth", "refresh"], capture_output=True, text=True, timeout=30)
        ok = result.returncode == 0 or "Refreshed" in result.stdout
        if logger:
            if ok:
                logger.info("Tidal token refreshed")
            else:
                logger.warning("Tidal token refresh failed: %s %s", result.stdout.strip()[:200], result.stderr.strip()[:200])
        return ok
    except Exception as exc:  # noqa: BLE001
        if logger:
            logger.warning("Tidal token refresh error: %s", exc)
        return False


def ensure_tidal_token(logger: Optional[logging.Logger] = None, min_remaining: int = 3600) -> bool:
    """Refresh the Tidal token only when it is missing or expires within `min_remaining` seconds.

    Avoids several automations hammering the refresh endpoint minutes apart.
    """
    expiry = tidal_token_expiry()
    if expiry and expiry - time.time() > min_remaining:
        if logger:
            logger.info("Tidal token valid for %.1f h", (expiry - time.time()) / 3600)
        return True
    return tidal_refresh_token(logger)


# --- track/artist matching ----------------------------------------------------------------
_FEAT_RE = re.compile(r"\s*[\(\[](?:feat|ft|with)\.?\s[^\)\]]*[\)\]]", re.IGNORECASE)
_ARTIST_SPLIT_RE = re.compile(r"\s*(?:;|,|&|\bfeat\.?|\bft\.?|\bx\b|\bwith\b)\s*", re.IGNORECASE)


def title_key(text):
    """Loose track-title key: case, punctuation and '(feat. X)' do not matter.

    Remix/version parentheticals are kept on purpose — 'harvest sky (Milkfish
    remix)' is a different recording from 'harvest sky'.
    """
    text = _FEAT_RE.sub("", text or "")
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", text.lower())).strip()


def artist_names(text):
    """'Ninajirachi; BRUX' -> {'ninajirachi', 'brux'} (Navidrome joins collaborators with '; ')."""
    return {" ".join(p.lower().split()) for p in _ARTIST_SPLIT_RE.split(text or "") if p.strip()}


# --- filesystem helpers -----------------------------------------------------------------------
_FS_UNSAFE = re.compile(r'[\\/:"*?<>|]+')


def _norm(text: str) -> str:
    """Normalise a name the way it ends up on disk: tiddl strips \\ / : " * ? < > |
    from folder names, so 'NEVER ENOUGH: VERSIONS' is the folder 'NEVER ENOUGH VERSIONS'."""
    return " ".join(_FS_UNSAFE.sub("", (text or "")).strip().lower().split())


def find_album_dirs(artist: str, album: str, root: Path = MUSIC_ROOT) -> list[Path]:
    """All /<artist>/<album>/ folders matching case-insensitively (tiddl sanitises names,
    and Tidal's casing differs from the scrobble source's, so an exact path lookup often misses)."""
    artist_n, album_n = _norm(artist), _norm(album)
    if not artist_n or not album_n:
        return []
    out: list[Path] = []
    try:
        for artist_dir in root.iterdir():
            if not artist_dir.is_dir() or _norm(artist_dir.name) != artist_n:
                continue
            for album_dir in artist_dir.iterdir():
                if album_dir.is_dir() and _norm(album_dir.name) == album_n:
                    out.append(album_dir)
    except OSError:
        return []
    return out


def audio_files(directory: Path) -> list[Path]:
    try:
        return sorted(p for p in directory.iterdir() if p.is_file() and p.suffix.lower() in AUDIO_EXTS)
    except OSError:
        return []


def count_audio_files(artist: str, album: str, root: Path = MUSIC_ROOT) -> int:
    return sum(len(audio_files(d)) for d in find_album_dirs(artist, album, root))


def fmt_list(items: Iterable[str], max_items: int = 10, prefix: str = "  ") -> str:
    items = list(items)
    lines = [f"{prefix}{x}" for x in items[:max_items]]
    if len(items) > max_items:
        lines.append(f"{prefix}… and {len(items) - max_items} more")
    return "\n".join(lines)
