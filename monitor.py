#!/usr/bin/env python3
"""
TIDAL Auto-Monitor - Improved version with reliability fixes:
- Auth check before downloads (notifies if broken)
- Failed download tracking with retry
- Notifications on failures, not just success
"""
import sys, sqlite3, subprocess, time, json, re, os, logging
from pathlib import Path
from datetime import datetime
from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parent))
import musiclib as m
import library_cleanup

NTFY_URL = m.NTFY_URL

try:
    from dedup_lib import (
        index_file, find_existing_fingerprints, fingerprint_file,
        compare_fingerprints, FingerprintResult,
    )
    from dedup_lib import normalize as dedup_normalize
    DEDUP_AVAILABLE = True
except ImportError:
    DEDUP_AVAILABLE = False

load_dotenv()

PROJECT_ROOT = Path(__file__).resolve().parent
DATABASE_PATH = PROJECT_ROOT / 'database' / 'monitor.db'
LOG_DIR = PROJECT_ROOT / 'logs'
LOG_FILE = LOG_DIR / 'monitor.log'
MUSIC_ROOT = Path(os.getenv('MUSIC_ROOT', '/mnt/photos/flac_music'))
TIDDL_BINARY = os.getenv('TIDDL_BINARY', str(Path.home() / '.local' / 'bin' / 'tiddl'))
SMART_DOWNLOAD = str(PROJECT_ROOT / 'smart_download.py')
PLAY_THRESHOLD = 3
LISTEN_LOOKBACK = 14 * 86400   # re-read this far back: phones deliver plays they held offline late
NAVIDROME_CONTAINER = "navidrome"
NAVIDROME_DB = "/data/navidrome.db"
MAX_RETRIES = 3
RETRY_BATCH = 10          # failed albums retried per run
WATCH_INTERVAL = 7 * 86400   # re-check a watched artist for a full album weekly...
WATCH_MAX_AGE = 180 * 86400  # ...for up to 6 months
RETIRED = []                 # singles retired this run (their playlist slots get re-pointed)

_logger = m.setup_logger('auto-library', LOG_FILE.name)
_LEVELS = {'INFO': logging.INFO, 'WARNING': logging.WARNING, 'ERROR': logging.ERROR}

def log(message, level='INFO'):
    """Rotating logs/monitor.log + stdout (the journal under systemd). Nothing is written twice."""
    if level == 'SUCCESS':
        _logger.info('SUCCESS: %s', message)
    else:
        _logger.log(_LEVELS.get(level, logging.INFO), message)

def notify(title, message, tags="musical_note", priority="default"):
    m.notify(title, message, tags, priority, logger=_logger)

def normalize(text):
    if not text:
        return ""
    return re.sub(r"\s+", " ", text.strip().lower())


def parse_expected_track_count(combined_output):
    """Extract the track count from smart_download's 'Best match' log line.

    smart_download.py prints `Best match: {artist} - {album} ({N} tracks)` on
    success. We use that N to compare against the actual files on disk so
    partial downloads (where tiddl silently dropped tracks) get surfaced
    instead of recorded as a clean success.
    """
    for line in combined_output.split('\n'):
        match = re.search(r'Best match:.*\((\d+)\s*tracks?\)', line, re.IGNORECASE)
        if match:
            return int(match.group(1))
    return None


def count_local_audio_files(artist, album):
    """Count .flac + .m4a files in any /<artist>/<album>/ folder (case-insensitive).

    Returns total across all folder variants that match (handles casing
    differences from Tidal metadata, e.g. 'Charli xcx' vs 'Charli XCX').
    Does NOT match Deluxe/parenthetical variants — exact album name only.
    """
    return m.count_audio_files(artist, album, root=MUSIC_ROOT)


def post_download_dedup_check(conn, artist, album):
    """After a successful download, fingerprint new files and flag duplicates.

    Inserts dedup_findings rows (status='protected') for any new file that
    audio-matches an existing fingerprint. Safe to call repeatedly.
    """
    if not DEDUP_AVAILABLE:
        return
    import sqlite3 as _sqlite3
    import uuid as _uuid
    from base64 import b64decode
    from struct import unpack
    new_files = []
    for album_dir in m.find_album_dirs(artist, album, root=MUSIC_ROOT):
        new_files.extend(m.audio_files(album_dir))
    if not new_files:
        return
    suspect_dupes = []
    for f in new_files:
        try:
            from mutagen import File as MutagenFile
            tags = MutagenFile(str(f))
            title = (tags.get('title', [''])[0] if tags and tags.get('title') else '') or f.stem
            index_file(conn, f, artist, album, title)
            n_artist, n_title = dedup_normalize(artist), dedup_normalize(title)
            rows = find_existing_fingerprints(conn, n_artist, n_title)
            new_fp = fingerprint_file(f)
            for row in rows:
                if Path(row['filepath']).resolve() == f.resolve() or not Path(row['filepath']).exists():
                    continue   # itself, or a file since trashed (e.g. a retired single)
                # Reconstruct FingerprintResult from the stored base64. The
                # stored value uses URL-safe base64 with a leading 0x01 format
                # byte that must be stripped before 4-byte-aligned unpacking
                # (mirrors fingerprint_file in dedup_lib).
                raw = b64decode(
                    row['fingerprint'].translate(str.maketrans('-_', '+/'))
                    + '=' * (-len(row['fingerprint']) % 4)
                )
                if raw and raw[0] == 0x01:
                    raw = raw[1:]
                n_ints = len(raw) // 4
                row_fp = FingerprintResult(
                    duration_ms=row['duration_ms'],
                    fingerprint_b64=row['fingerprint'],
                    fingerprint_version=row['fingerprint_version'],
                    raw_ints=unpack(f'>{n_ints}i', raw[:n_ints * 4]),
                )
                sim = compare_fingerprints(new_fp, row_fp)
                if sim >= 0.95:
                    already = conn.execute(
                        "SELECT 1 FROM dedup_findings WHERE filepath = ? AND matched_path = ? AND status != 'deleted'",
                        (str(f), row['filepath'])).fetchone()
                    if already:
                        continue
                    group_id = str(_uuid.uuid4())
                    try:
                        conn.execute("""
                            INSERT INTO dedup_findings
                                (group_id, filepath, artist, album, title, similarity,
                                 matched_path, status, size_bytes, added_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, 'protected', ?, datetime('now'))
                        """, (group_id, str(f), artist, album, title, sim,
                              row['filepath'], f.stat().st_size))
                        suspect_dupes.append((str(f), row['filepath'], sim))
                    except _sqlite3.IntegrityError:
                        pass  # duplicate (group_id, filepath) — already flagged
        except Exception as e:
            log(f'Post-download fingerprint failed for {f}: {e}', 'WARNING')
    conn.commit()
    if suspect_dupes:
        msg = f'{artist} - {album}: {len(suspect_dupes)} tracks already exist elsewhere'
        log(f'DUPLICATE DETECTED: {msg}', 'WARNING')
        notify('Duplicate Downloaded', msg, tags='warning,duplicate')
    return len(suspect_dupes)

def get_token_expiry():
    """Read token expiry time from tiddl config."""
    config_paths = [Path.home() / "tiddl.json", Path.home() / ".config" / "tiddl" / "config.json"]
    for path in config_paths:
        if path.exists():
            try:
                with open(path) as f:
                    cfg = json.load(f)
                return cfg.get("auth", {}).get("expires")
            except Exception:
                pass
    return None

def try_refresh_token():
    """Attempt to refresh the tiddl auth token non-interactively."""
    try:
        result = subprocess.run(
            [TIDDL_BINARY, "auth", "refresh"],
            capture_output=True, text=True, timeout=30
        )
        if result.returncode == 0 or "Refreshed" in result.stdout:
            log("Token refreshed successfully")
            return True
        log(f"Token refresh failed: {result.stdout.strip()} {result.stderr.strip()}", "WARNING")
        return False
    except Exception as e:
        log(f"Token refresh error: {e}", "WARNING")
        return False

def check_tiddl_patch():
    """Verify tiddl exceptions.py has the **_ patch applied.

    tiddl's api.py does `raise ApiError(**data)` where data is the raw Tidal
    response, but the upstream constructor only accepts (status, subStatus,
    userMessage). Any extra key in the response (timestamp, path, ...) makes
    the constructor raise TypeError — which tiddl's download loop swallows
    per-track, silently leaving albums half-downloaded. Upstream marked this
    wontfix (issue #351). We patch exceptions.py locally; this check catches
    a missing patch (typically after a pipx upgrade) before it corrupts more
    downloads.
    """
    TIDDL_PYTHON = os.getenv(
        'TIDDL_PYTHON',
        str(Path.home() / ".local/share/pipx/venvs/tiddl/bin/python"),
    )
    code = (
        "from tiddl.exceptions import ApiError, AuthError\n"
        "try:\n"
        "    ApiError(status=404, subStatus='x', userMessage='y', extra='ignored')\n"
        "    AuthError(status=401, error='x', sub_status='y', error_description='z', extra='ignored')\n"
        "    print('OK')\n"
        "except TypeError as e:\n"
        "    print(f'FAIL: {e}')\n"
    )
    try:
        result = subprocess.run(
            [TIDDL_PYTHON, "-c", code],
            capture_output=True, text=True, timeout=10
        )
        return "OK" in result.stdout
    except Exception as e:
        log(f"Could not verify tiddl patch: {e}", "WARNING")
        return False


def check_tiddl_auth():
    """Check tiddl auth with proactive refresh and auto-recovery."""
    # Refresh whenever the token is within 24h of expiry. Tidal tokens are
    # short-lived enough that this typically fires every run.
    expiry = get_token_expiry()
    if expiry and time.time() > expiry - 86400:
        remaining_hours = (expiry - time.time()) / 3600
        if remaining_hours <= 0:
            log("Token expired — refreshing")
        else:
            log(f"Token expires in {remaining_hours:.1f} hours — refreshing")
        if try_refresh_token():
            # Verify the new token works
            expiry = get_token_expiry()
            if expiry:
                log(f"New token valid until {datetime.fromtimestamp(expiry).strftime('%Y-%m-%d %H:%M')}")
        else:
            log("Proactive refresh failed, will retry on next run", "WARNING")

    # Actual auth check via API call
    TIDDL_PYTHON = os.getenv('TIDDL_PYTHON', str(Path.home() / ".local/share/pipx/venvs/tiddl/bin/python"))
    code = '''
from tiddl.api import TidalApi
from tiddl.config import Config
try:
    config = Config.fromFile()
    api = TidalApi(config.auth.token, config.auth.user_id, config.auth.country_code)
    api.getSearch("test")
    print("OK")
except Exception as e:
    print(f"FAIL: {e}")
'''
    try:
        result = subprocess.run(
            [TIDDL_PYTHON, "-c", code],
            capture_output=True, text=True, timeout=15
        )
        if "OK" in result.stdout:
            return True, None
        error = result.stdout.strip() + " " + result.stderr.strip()
        if "401" in error or "expired" in error.lower() or "login" in error.lower():
            # Auto-recovery: try refreshing on auth failure
            log("Auth expired — attempting auto-refresh", "WARNING")
            if try_refresh_token():
                # Re-check after refresh
                result2 = subprocess.run(
                    [TIDDL_PYTHON, "-c", code],
                    capture_output=True, text=True, timeout=15
                )
                if "OK" in result2.stdout:
                    log("Auth restored via auto-refresh")
                    return True, None
                error = result2.stdout.strip() + " " + result2.stderr.strip()
            return False, f"Auth expired, auto-refresh failed: {error[:200]}"
        return False, f"Auth check failed: {error[:200]}"
    except subprocess.TimeoutExpired:
        return False, "Auth check timed out"
    except Exception as e:
        return False, f"Auth check failed: {e}"

def db_connect():
    """SQLite connection with a long busy timeout.

    The dedup scan, lyrics fetch and this monitor all write to monitor.db.
    sqlite3's 5 s default made the monitor die with "database is locked"
    mid-download; WAL plus a 60 s timeout lets them interleave instead.
    """
    conn = sqlite3.connect(DATABASE_PATH, timeout=60)
    # Row (not plain tuples) so dedup_lib's helpers can use row['filepath'].
    # Row still supports integer indexing and unpacking, so the rest of this
    # module is unaffected. Without it every post-download duplicate check
    # died with "tuple indices must be integers".
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=60000")
    except sqlite3.OperationalError:
        pass
    return conn


def init_database():
    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = db_connect()
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS tracks
                 (id INTEGER PRIMARY KEY AUTOINCREMENT, artist TEXT, track TEXT, album TEXT,
                  play_count INTEGER DEFAULT 0, first_seen TIMESTAMP, last_played TIMESTAMP,
                  UNIQUE(artist, track, album))''')
    c.execute('''CREATE TABLE IF NOT EXISTS downloaded_albums
                 (id INTEGER PRIMARY KEY AUTOINCREMENT, artist TEXT, album TEXT,
                  download_date TIMESTAMP, file_count INTEGER, UNIQUE(artist, album))''')
    c.execute('''CREATE TABLE IF NOT EXISTS daemon_state (key TEXT PRIMARY KEY, value TEXT)''')
    # New table for failed downloads that need retry
    c.execute('''CREATE TABLE IF NOT EXISTS failed_downloads
                 (id INTEGER PRIMARY KEY AUTOINCREMENT, artist TEXT, album TEXT,
                  fail_count INTEGER DEFAULT 1, first_failed TIMESTAMP, last_failed TIMESTAMP,
                  last_error TEXT, UNIQUE(artist, album))''')
    c.execute('''CREATE TABLE IF NOT EXISTS album_watch
                 (id INTEGER PRIMARY KEY AUTOINCREMENT, artist TEXT, track_title TEXT,
                  added TIMESTAMP, source TEXT, check_count INTEGER DEFAULT 0,
                  UNIQUE(artist, track_title))''')
    # Migrate existing album_watch tables: add check_count if missing.
    c.execute("PRAGMA table_info(album_watch)")
    columns = [row[1] for row in c.fetchall()]
    if 'check_count' not in columns:
        c.execute("ALTER TABLE album_watch ADD COLUMN check_count INTEGER DEFAULT 0")
        log('Migrated album_watch: added check_count column')
    if 'last_checked' not in columns:
        c.execute("ALTER TABLE album_watch ADD COLUMN last_checked REAL")
        log('Migrated album_watch: added last_checked column')
    c.execute("PRAGMA table_info(failed_downloads)")
    if 'track' not in [row[1] for row in c.fetchall()]:
        c.execute("ALTER TABLE failed_downloads ADD COLUMN track TEXT")
        log('Migrated failed_downloads: added track column')
    # Every listen already added to tracks.play_count, so overlapping reads never count one twice.
    # No artist in the key: Koito's artist names get merged and split by hand.
    c.execute('''CREATE TABLE IF NOT EXISTS counted_listens
                 (listened_at INTEGER, title TEXT, PRIMARY KEY (listened_at, title)) WITHOUT ROWID''')
    # Listens before this moment predate the table and were counted by the old time cursor.
    c.execute("""INSERT OR IGNORE INTO daemon_state (key, value) VALUES ('counted_since',
                 COALESCE((SELECT value FROM daemon_state WHERE key='last_check_time'), ?))""", (str(int(time.time())),))
    conn.commit()
    conn.close()
    log('Database initialized')

def get_last_check_time():
    conn = db_connect()
    c = conn.cursor()
    c.execute("SELECT value FROM daemon_state WHERE key='last_check_time'")
    result = c.fetchone()
    conn.close()
    return int(result[0]) if result else int(time.time())

def set_last_check_time(timestamp):
    conn = db_connect()
    c = conn.cursor()
    c.execute("INSERT OR REPLACE INTO daemon_state (key, value) VALUES ('last_check_time', ?)", (str(timestamp),))
    conn.commit()
    conn.close()

def _get_state_int(key):
    conn = db_connect()
    row = conn.execute("SELECT value FROM daemon_state WHERE key=?", (key,)).fetchone()
    conn.close()
    return int(row[0]) if row else 0

def _set_state(key, value):
    conn = db_connect()
    conn.execute("INSERT OR REPLACE INTO daemon_state (key, value) VALUES (?, ?)", (key, str(value)))
    conn.commit()
    conn.close()

def get_last_auth_alert():
    """Get timestamp of last auth alert to avoid spamming."""
    conn = db_connect()
    c = conn.cursor()
    c.execute("SELECT value FROM daemon_state WHERE key='last_auth_alert'")
    result = c.fetchone()
    conn.close()
    return int(result[0]) if result else 0

def set_last_auth_alert(timestamp):
    conn = db_connect()
    c = conn.cursor()
    c.execute("INSERT OR REPLACE INTO daemon_state (key, value) VALUES ('last_auth_alert', ?)", (str(timestamp),))
    conn.commit()
    conn.close()

def record_failed_download(artist, album, error_msg, track=None):
    """Record a failed download for later retry; say so once when it is given up on.

    Replaces a daily "N albums permanently failed" digest that re-sent the
    same list at high priority forever — every entry on it turned out to be
    in the library already under another name.
    """
    conn = db_connect()
    c = conn.cursor()
    c.execute("""INSERT INTO failed_downloads (artist, album, fail_count, first_failed, last_failed, last_error, track)
                 VALUES (?, ?, 1, datetime('now'), datetime('now'), ?, ?)
                 ON CONFLICT(artist, album) DO UPDATE SET
                     fail_count = fail_count + 1, last_failed = datetime('now'), last_error = excluded.last_error,
                     track = COALESCE(excluded.track, track)""",
              (artist, album, error_msg, track))
    fails = c.execute("SELECT fail_count, track FROM failed_downloads WHERE artist = ? AND album = ?",
                      (artist, album)).fetchone()
    conn.commit()
    conn.close()
    if fails and fails[0] == MAX_RETRIES and 'auth' not in (error_msg or '').lower():
        played = f" (you played '{fails[1]}' {PLAY_THRESHOLD}x)" if fails[1] else ""
        log(f'Giving up after {MAX_RETRIES} tries: {artist} - {album}: {error_msg}', 'WARNING')
        notify('Album not downloadable', f'{artist} - {album}{played}\n{(error_msg or "")[:120]}\n'
               'Stopped retrying.', 'x', 'default')

def get_failed_downloads_for_retry():
    """Get downloads that failed but haven't exceeded retry limit."""
    conn = db_connect()
    c = conn.cursor()
    c.execute("""SELECT artist, album, fail_count, track FROM failed_downloads
                 WHERE fail_count < ? ORDER BY last_failed ASC LIMIT ?""", (MAX_RETRIES, RETRY_BATCH))
    results = c.fetchall()
    conn.close()
    return [{'artist': r[0], 'album': r[1], 'fail_count': r[2], 'track': r[3]} for r in results]

def clear_failed_download(artist, album):
    """Remove from failed downloads after successful download."""
    conn = db_connect()
    c = conn.cursor()
    c.execute("DELETE FROM failed_downloads WHERE LOWER(artist)=LOWER(?) AND LOWER(album)=LOWER(?)", (artist, album))
    conn.commit()
    conn.close()

def fetch_recent_scrobbles(since_timestamp):
    """Every listen since `since_timestamp` as [{artist, track, album, timestamp}], from Koito (Navidrome
    scrobbles every play there). None = Koito could not be read, so the caller must not advance its
    cursor; [] = genuinely nothing new."""
    return m.koito_listens(since_timestamp, _logger)

def listens_since(last_check):
    """Where to start reading: LISTEN_LOOKBACK before the last check, never before counted_listens began."""
    return max(last_check - LISTEN_LOOKBACK, _get_state_int('counted_since'))

def update_play_counts(scrobbles):
    """Add each listen not counted before; return the tracks that just reached PLAY_THRESHOLD.

    Players name collaborations differently ('1tbsp' on the phone, '1tbsp, Ninajirachi' on the
    desktop), so a listen joins an existing row with the same title and album and a shared artist.
    """
    conn = db_connect()
    c = conn.cursor()
    rows = {}
    for row in c.execute('SELECT id, artist, track, album, play_count FROM tracks'):
        rows.setdefault((m.title_key(row['track']), (row['album'] or '').lower()), []).append(dict(row))
    tracks_to_download, new = [], 0
    for scrobble in scrobbles:
        artist, track, album = scrobble['artist'], scrobble['track'], scrobble['album']
        if not album or album == 'Unknown':
            continue
        # An all-punctuation title has an empty title_key; keep such titles apart.
        title = m.title_key(track) or track
        c.execute('INSERT OR IGNORE INTO counted_listens VALUES (?, ?)', (scrobble['timestamp'], title))
        if not c.rowcount:
            continue
        new += 1
        group = rows.setdefault((m.title_key(track), album.lower()), [])
        same = [r for r in group if r['artist'] == artist and r['track'] == track
                or m.title_key(track) and m.artist_names(r['artist']) & m.artist_names(artist)]
        if same:
            row = max(same, key=lambda r: r['play_count'])
            row['play_count'] += 1
            c.execute("UPDATE tracks SET play_count = ?, last_played = datetime('now') WHERE id = ?",
                      (row['play_count'], row['id']))
        else:
            c.execute("""INSERT INTO tracks (artist, track, album, play_count, first_seen, last_played)
                         VALUES (?, ?, ?, 1, datetime('now'), datetime('now'))""", (artist, track, album))
            row = {'id': c.lastrowid, 'artist': artist, 'track': track, 'album': album, 'play_count': 1}
            group.append(row)
        if row['play_count'] == PLAY_THRESHOLD:
            log(f"Track hit threshold: {row['artist']} - {row['track']} (Album: {row['album']})")
            tracks_to_download.append({k: row[k] for k in ('artist', 'track', 'album')})
    conn.commit()
    conn.close()
    log(f'{new} of {len(scrobbles)} listens were new')
    return tracks_to_download

# Shared with library_cleanup (playlist repair) and the tests.
title_key = m.title_key
artist_names = m.artist_names


class LibraryChecker:
    def __init__(self):
        self.library_albums = set()
        self.library_tracks = {}   # title_key -> [(artist names, album), ...]
        self.downloaded_albums = set()
        self._loaded = False

    def load(self):
        if self._loaded:
            return
        self._load_from_navidrome()
        self._load_download_history()
        self._loaded = True

    def _load_from_navidrome(self):
        try:
            rows = m.navidrome_sql("SELECT artist, album_artist, album, title FROM media_file", timeout=60)
        except Exception as e:
            log(f"Failed to load Navidrome index: {e}", "WARNING")
            return
        for r in rows:
            album = normalize(r.get("album"))
            names = artist_names(r.get("artist")) | artist_names(r.get("album_artist"))
            for name in names:
                self.library_albums.add((name, album))
            self.library_tracks.setdefault(title_key(r.get("title")), []).append((names, album))
        log(f"Navidrome index: {len(self.library_albums)} albums, {len(self.library_tracks)} tracks")

    def _load_download_history(self):
        try:
            conn = db_connect()
            c = conn.cursor()
            c.execute("SELECT lower(artist), lower(album) FROM downloaded_albums")
            for artist, album in c.fetchall():
                self.downloaded_albums.add((normalize(artist), normalize(album)))
            conn.close()
            log(f"Download history: {len(self.downloaded_albums)} albums")
        except Exception as e:
            log(f"Failed to load download history: {e}", "WARNING")

    def is_album_owned(self, artist, album):
        key = (normalize(artist), normalize(album))
        if key in self.downloaded_albums:
            return True, "history"
        if key in self.library_albums:
            return True, "navidrome"
        if self._exists_on_disk(artist, album):
            return True, "disk"
        return False, None

    def find_track(self, artist, track, album=None):
        """Album name if this track is already in the library, else None.

        A hit needs the same title plus either a shared artist (collaborations
        are filed under the lead artist: the scrobble 'Brux - How Could U' is
        'Ninajirachi; BRUX' on disk) or the same album name (artist aliases:
        'dltzk - frailty' is Jane Remover's 'Frailty').
        """
        wanted_names, album_norm = artist_names(artist), normalize(album)
        for names, lib_album in self.library_tracks.get(title_key(track), []):
            if names & wanted_names or (album_norm and lib_album == album_norm):
                return lib_album
        return None

    def _exists_on_disk(self, artist, album):
        artist_norm, album_norm = normalize(artist), normalize(album)
        if not MUSIC_ROOT.exists():
            return False
        try:
            for artist_dir in MUSIC_ROOT.iterdir():
                if not artist_dir.is_dir():
                    continue
                if normalize(artist_dir.name) != artist_norm:
                    continue
                for album_dir in artist_dir.iterdir():
                    if album_dir.is_dir() and normalize(album_dir.name) == album_norm:
                        return True
        except:
            pass
        return False

    def record_download(self, artist, album, file_count=None):
        key = (normalize(artist), normalize(album))
        self.downloaded_albums.add(key)
        if file_count is None:
            file_count = count_local_audio_files(artist, album)
        try:
            conn = db_connect()
            c = conn.cursor()
            # Insert if missing (preserves UNIQUE constraint); always update
            # file_count so the column reflects reality after each download.
            c.execute(
                "INSERT OR IGNORE INTO downloaded_albums (artist, album, download_date, file_count) "
                "VALUES (?, ?, datetime('now'), ?)",
                (artist, album, file_count),
            )
            c.execute(
                "UPDATE downloaded_albums SET file_count = ? "
                "WHERE LOWER(artist) = LOWER(?) AND LOWER(album) = LOWER(?)",
                (file_count, artist, album),
            )
            conn.commit()
            conn.close()
        except Exception as e:
            log(f"Failed to record download: {e}", "WARNING")

def download_album(artist, album, checker, min_tracks=2, track=None):
    log(f'Smart downloading: {artist} - {album}')
    cmd = ['python3', SMART_DOWNLOAD, artist, album, str(min_tracks)]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
        combined_output = result.stdout + result.stderr

        # Log key output for debugging
        for line in combined_output.split('\n'):
            if line.strip() and ('Candidate' in line or 'Best match' in line or 'ERROR' in line or 'Downloading' in line or 'API_Error' in line):
                log(f'  {line.strip()}')

        # Check for auth failure (from new ApiError in smart_download)
        if 'login first' in combined_output.lower() or 'auth expired' in combined_output.lower() or 'api_error' in combined_output.lower():
            log(f'Auth failed during download: {artist} - {album}', 'ERROR')
            record_failed_download(artist, album, "Auth expired", track)
            return False, "auth_failed"

        # Tidal's copy of this album is already on disk under Tidal's title
        # (the scrobble source spelled it differently). Remember it under the requested
        # name too so it is not looked up again.
        mo = re.search(r'^ALREADY OWNED: (.+)$', combined_output, re.MULTILINE)
        if result.returncode == 3 and mo:
            log(f'Already owned as "{mo.group(1)}": {artist} - {album}')
            checker.record_download(artist, album, file_count=0)
            clear_failed_download(artist, album)
            return False, "owned"

        # Check for not found
        if 'could not find matching album' in combined_output.lower():
            log(f'Not found on Tidal: {artist} - {album}', 'WARNING')
            record_failed_download(artist, album, "Not found on Tidal", track)
            return False, "not_found"


        if result.returncode == 0 and 'Best match' in combined_output:
            expected = parse_expected_track_count(combined_output)
            album_dirs = m.find_album_dirs(artist, album, root=MUSIC_ROOT)
            if not album_dirs:
                # Singles/deluxe editions land under Tidal's album title, not the scrobbled one.
                mt = re.search(r'Best match:\s*(.+?) - (.+) \(-?\d+ tracks?\)\s*$', combined_output, re.MULTILINE)
                if mt:
                    album_dirs = m.find_album_dirs(mt.group(1), mt.group(2), root=MUSIC_ROOT)
            for d in album_dirs:     # a re-download of an old album renames every track
                library_cleanup.dedupe_renumbered(d, _logger)
                library_cleanup.unify_album_tags(d, _logger)
            broken = library_cleanup.remove_broken_files(album_dirs, _logger)
            if broken:
                # Removed so the retry re-downloads them (tiddl skips files that exist).
                log(f'CORRUPT DOWNLOAD: {artist} - {album}: {len(broken)} file(s) do not decode', 'ERROR')
                record_failed_download(artist, album, f"{len(broken)} corrupt file(s), removed for re-download", track)
                return False, "download_failed"
            actual = sum(len(m.audio_files(d)) for d in album_dirs)
            if actual == 0:
                # tiddl exited 0 but nothing is on disk. Seen for a whole week
                # when the USB drive died: 21 albums were recorded as owned
                # and never retried. Treat as a failure so it is retried.
                log(f'NO FILES ON DISK after download: {artist} - {album}', 'ERROR')
                record_failed_download(artist, album, "tiddl reported success but no files on disk", track)
                return False, "download_failed"
            log(f'Successfully downloaded: {artist} - {album}', 'SUCCESS')
            if expected is not None and actual < expected:
                # Partial download — tiddl returned success but the disk has
                # fewer audio files than Tidal advertised. Surface it loudly
                # so silent corruption can't recur.
                msg = f'{artist} - {album}: {actual}/{expected} tracks on disk'
                log(f'PARTIAL DOWNLOAD DETECTED: {msg}', 'WARNING')
                notify('Album Partial Download', msg, 'warning,arrow_down', 'high')
            elif expected is not None:
                log(f'Verified: {actual}/{expected} tracks on disk')
            # Post-download dedup check: fingerprint new files, flag audio-identical
            # matches against existing library. Safe no-op if dedup_lib missing.
            try:
                dedup_conn = db_connect()
                post_download_dedup_check(dedup_conn, artist, album)
                dedup_conn.close()
            except Exception as e:
                log(f'Dedup check failed (non-fatal): {e}', 'WARNING')
            # A single this album now contains is redundant (it would show twice in Navidrome).
            retired = library_cleanup.retire_superseded_singles(album_dirs, _logger)
            RETIRED.extend(retired)
            extra = ("\nRemoved the single(s) it replaces: " + ", ".join(retired)) if retired else ""
            notify('Album Downloaded', f'{artist} - {album}{extra}', 'headphones,arrow_down')
            checker.record_download(artist, album, file_count=actual)
            clear_failed_download(artist, album)
            return True, None
        
        error_msg = combined_output[:300] if combined_output else f"Exit code {result.returncode}"
        log(f'Failed: {artist} - {album}', 'ERROR')
        record_failed_download(artist, album, error_msg, track)
        return False, "download_failed"
    except Exception as e:
        log(f'Exception: {e}', 'ERROR')
        record_failed_download(artist, album, str(e), track)
        return False, "exception"


def process_downloads(tracks_to_download, checker):
    albums_to_download = {}
    for track in tracks_to_download:
        key = (track['artist'], track['album'])
        if key not in albums_to_download:
            albums_to_download[key] = track
    log(f'Found {len(albums_to_download)} unique albums to check')
    downloaded_count, skipped_count, failed_count = 0, 0, 0
    failed_albums = []  # (artist, album, error_type)

    for (artist, album), track in albums_to_download.items():
        owned, reason = checker.is_album_owned(artist, album)
        if owned:
            log(f'Album already owned ({reason}): {artist} - {album}')
            skipped_count += 1
            continue
        existing_album = checker.find_track(artist, track['track'], album)
        if existing_album is not None:
            log(f'Track exists in "{existing_album}": {artist} - {track["track"]}. Skipping: {album}')
            skipped_count += 1
            continue
        success, error_type = download_album(artist, album, checker, track=track['track'])
        if success:
            downloaded_count += 1
        elif error_type == "owned":
            skipped_count += 1
        else:
            failed_count += 1
            failed_albums.append((artist, album, error_type))
            if error_type == "auth_failed":
                # Stop trying if auth is broken
                log("Auth failed - stopping further downloads", "ERROR")
                break
        time.sleep(5)

    log(f'Summary: {downloaded_count} downloaded, {skipped_count} skipped, {failed_count} failed')

    # Not-found albums are retried and reported once if they are given up on
    # (record_failed_download); only real download errors are pushed now.
    failed_albums = [f for f in failed_albums if f[2] != "not_found"]
    if failed_albums:
        lines = []
        for artist, album, error_type in failed_albums:
            reason = {"not_found": "not on Tidal", "auth_failed": "auth expired",
                      "download_failed": "download error", "exception": "exception"}.get(error_type, error_type)
            lines.append(f"  {artist} - {album} ({reason})")
        msg = f"{len(failed_albums)} album(s) failed:\n" + "\n".join(lines)
        notify('Download Failures', msg, 'warning', 'high')

    return downloaded_count

def retry_failed_downloads(checker):
    """Retry previously failed downloads — unless the track has turned up in the library."""
    failed = get_failed_downloads_for_retry()
    if not failed:
        return 0

    log(f"Retrying {len(failed)} previously failed downloads")
    success_count = 0

    for item in failed:
        artist, album, track = item['artist'], item['album'], item['track']
        owned, reason = checker.is_album_owned(artist, album)
        if not owned:
            # A single's "album" is usually its own title; legacy rows have no track.
            existing = checker.find_track(artist, track or album, album)
            if existing is not None:
                owned, reason = True, f'track is on "{existing}"'
        if owned:
            log(f"Retry skip - now owned ({reason}): {artist} - {album}")
            clear_failed_download(artist, album)
            continue

        success, error_type = download_album(artist, album, checker, track=track)
        if success:
            success_count += 1
        elif error_type == "auth_failed":
            break
        time.sleep(5)

    if success_count > 0:
        log(f"Retry summary: {success_count} succeeded")
    return success_count

def check_single_on_album(album_id, single_title):
    """Check if a watched single appears on a candidate album's tracklist."""
    TIDDL_PYTHON = os.getenv('TIDDL_PYTHON', str(Path.home() / ".local/share/pipx/venvs/tiddl/bin/python"))
    code = '''
from tiddl.api import TidalApi
from tiddl.config import Config
import sys
try:
    config = Config.fromFile()
    api = TidalApi(config.auth.token, config.auth.user_id, config.auth.country_code)
    tracks = api.getAlbumItems(''' + str(album_id) + ''')
    for item in tracks.items:
        if hasattr(item.item, 'title'):
            print(item.item.title)
except Exception as e:
    print(f"API_ERROR: {e}", file=sys.stderr)
    sys.exit(2)
'''
    try:
        result = subprocess.run([TIDDL_PYTHON, "-c", code], capture_output=True, text=True, timeout=15)
        if result.returncode != 0:
            return True  # API error — don't block, let it through
        track_titles = result.stdout.strip().lower().split("\n")
        single_lower = single_title.lower().strip()
        return any(single_lower in t for t in track_titles)
    except Exception:
        return True  # On error, don't block

def check_album_watch(checker):
    """Check watched artists (singles from Pitchfork etc.) for a full album.

    Each entry is checked at most once per WATCH_INTERVAL and dropped after
    WATCH_MAX_AGE — albums usually follow a single by months, so the old
    "28 checks then give up forever" cap silently abandoned every watch after
    a week. Returns the number of albums downloaded.
    """
    now = time.time()
    conn = db_connect()
    c = conn.cursor()
    c.execute("SELECT artist, track_title FROM album_watch "
              "WHERE added IS NOT NULL AND (julianday('now') - julianday(added)) * 86400 > ?", (WATCH_MAX_AGE,))
    expired = c.fetchall()
    for artist, title in expired:
        log(f"Album watch expired after 6 months: {artist} ('{title}')")
    c.execute("DELETE FROM album_watch WHERE added IS NOT NULL AND (julianday('now') - julianday(added)) * 86400 > ?",
              (WATCH_MAX_AGE,))
    c.execute("SELECT DISTINCT artist, track_title FROM album_watch "
              "WHERE last_checked IS NULL OR last_checked < ?", (now - WATCH_INTERVAL,))
    watched = [(row[0], row[1]) for row in c.fetchall()]
    c.execute("SELECT COUNT(*) FROM album_watch")
    total = c.fetchone()[0]
    conn.commit()
    conn.close()

    if not watched:
        if total:
            log(f"Album watch: {total} entries, none due (checked weekly)")
        return 0

    log(f"Checking album watch for {len(watched)} of {total} artists")

    TIDDL_PYTHON = os.getenv('TIDDL_PYTHON', str(Path.home() / ".local/share/pipx/venvs/tiddl/bin/python"))
    found_count = 0

    for artist, watched_single in watched:
        code = '''
from tiddl.api import TidalApi
from tiddl.config import Config
import sys
try:
    config = Config.fromFile()
    api = TidalApi(config.auth.token, config.auth.user_id, config.auth.country_code)
    results = api.getSearch("''' + artist.replace('"', '\\"') + '''")
except Exception as e:
    print(f"API_ERROR: {e}", file=sys.stderr)
    sys.exit(2)
for a in results.artists.items[:3]:
    print(f"ARTIST|{a.id}|{a.name}")
'''
        result = subprocess.run([TIDDL_PYTHON, "-c", code], capture_output=True, text=True, timeout=15)
        conn_mark = db_connect()
        conn_mark.execute("UPDATE album_watch SET check_count = check_count + 1, last_checked = ? "
                          "WHERE artist = ? AND track_title = ?", (now, artist, watched_single))
        conn_mark.commit()
        conn_mark.close()
        if result.returncode == 2:
            log(f"Album watch API error for {artist}", "WARNING")
            continue

        # Find matching artist
        artist_id = None
        for line in result.stdout.strip().split("\n"):
            parts = line.split("|")
            if len(parts) >= 3 and parts[0] == "ARTIST":
                if normalize(parts[2]) == normalize(artist):
                    artist_id = parts[1]
                    break
        if not artist_id:
            continue

        # Get their albums
        code2 = '''
from tiddl.api import TidalApi
from tiddl.config import Config
import sys
try:
    config = Config.fromFile()
    api = TidalApi(config.auth.token, config.auth.user_id, config.auth.country_code)
    results = api.getArtistAlbums(''' + artist_id + ''')
except Exception as e:
    print(f"API_ERROR: {e}", file=sys.stderr)
    sys.exit(2)
for a in results.items[:50]:
    print(f"{a.id}|{a.title}|{a.numberOfTracks}")
'''
        result2 = subprocess.run([TIDDL_PYTHON, "-c", code2], capture_output=True, text=True, timeout=15)
        if result2.returncode == 2:
            continue

        # Find full albums (>2 tracks) we don't own yet
        for line in result2.stdout.strip().split("\n"):
            parts = line.split("|")
            if len(parts) < 3:
                continue
            album_id, album_title, track_count = parts[0], parts[1], int(parts[2]) if parts[2].isdigit() else 0
            if track_count < 3:
                continue
            owned, _ = checker.is_album_owned(artist, album_title)
            if owned:
                continue

            # Verify the watched single is actually on this album
            if watched_single:
                single_on_album = check_single_on_album(album_id, watched_single)
                if not single_on_album:
                    log(f"  Skipping {album_title} — watched single '{watched_single}' not on this album")
                    continue

            log(f"Watch found new album: {artist} - {album_title} ({track_count} tracks)")
            success, error_type = download_album(artist, album_title, checker)
            if success:
                found_count += 1
                # Remove only the matched watch entry, not all entries for this artist
                conn2 = db_connect()
                conn2.execute("DELETE FROM album_watch WHERE artist = ? AND track_title = ?", (artist, watched_single))
                conn2.commit()
                conn2.close()
                log(f"Removed {artist} from album watch")
                break  # One new album per artist per run is enough
            time.sleep(5)
        time.sleep(2)

    if found_count:
        log(f"Album watch summary: {found_count} new full albums found")
    return found_count

def main():
    log('='*60)
    log('TIDAL Auto-Monitor Started')
    log('='*60)
    init_database()

    # The library lives on a USB drive that has silently dropped off before.
    # Bail out early (without advancing last_check_time, so no scrobbles are
    # lost) rather than "downloading" into a dead mount.
    if not m.ensure_library(_logger, "TIDAL monitor"):
        return 2

    # Verify tiddl patch BEFORE auth check — auth check itself can trigger
    # the bug. If the patch is missing, every download is silently corrupt.
    if not check_tiddl_patch():
        log("TIDDL PATCH MISSING — downloads will be silently corrupted", "ERROR")
        last_alert = get_last_auth_alert()
        if time.time() - last_alert > 86400:
            notify(
                'TIDAL Patch Missing',
                'tiddl exceptions.py **_ patch is gone (pipx upgrade?). '
                'Albums will download incomplete. Re-apply: python3 scripts/patch_tiddl.py',
                'warning,bug', 'urgent',
            )
            set_last_auth_alert(int(time.time()))
    else:
        log("tiddl exceptions.py patch verified OK")

    # Check tiddl auth first
    auth_ok, auth_error = check_tiddl_auth()
    if not auth_ok:
        log(f"TIDDL AUTH CHECK FAILED: {auth_error}", "ERROR")
        # Only alert once per 24 hours to avoid spam
        last_alert = get_last_auth_alert()
        if time.time() - last_alert > 86400:
            notify('TIDAL Auth Broken', auth_error, 'warning,lock', 'urgent')
            set_last_auth_alert(int(time.time()))
        # Still update play counts even if we can't download
    else:
        log("TIDDL auth verified OK")
    
    checker = LibraryChecker()
    checker.load()
    last_check = get_last_check_time()
    log(f"Last check: {datetime.fromtimestamp(last_check).strftime('%Y-%m-%d %H:%M:%S')}")
    log('Fetching listens from Koito ...')
    scrobbles = fetch_recent_scrobbles(listens_since(last_check))
    fetch_failed = scrobbles is None
    if fetch_failed:
        # Until 2026-12-24 a failed fetch returned [] and the cursor still moved on, so plays were silently never
        # counted (Last.fm read API went Pro-only on 2026-12-01). Now: keep the cursor, alert once a day.
        scrobbles = []
        if time.time() - _get_state_int('last_fetch_alert') > 86400:
            notify('Music monitor: can\'t read listening history',
                   'Fetching scrobbles failed, so plays are not being counted (nothing is lost: the monitor will '
                   'catch up once reading works again). See ~/projects/auto-library/logs/monitor.log.',
                   'warning', 'high')
            _set_state('last_fetch_alert', int(time.time()))
    log(f'Read {len(scrobbles)} listens from Koito (overlaps earlier checks)')
    current_time = int(time.time())
    
    downloads = 0
    if not scrobbles:
        log('No new scrobbles')
    else:
        tracks_to_download = update_play_counts(scrobbles)
        log(f'{len(tracks_to_download)} tracks hit the {PLAY_THRESHOLD}-play threshold')
        if tracks_to_download and auth_ok:
            downloads += process_downloads(tracks_to_download, checker)
        elif tracks_to_download and not auth_ok:
            log(f"Skipping {len(tracks_to_download)} downloads due to auth failure", "WARNING")
            # Record them as failed so they'll be retried
            for track in tracks_to_download:
                record_failed_download(track['artist'], track['album'], "Auth was broken", track['track'])
    
    # Retry failed downloads if auth is OK
    if auth_ok:
        downloads += retry_failed_downloads(checker)
        downloads += check_album_watch(checker) or 0

    if downloads:
        log(f"Navidrome rescan ({downloads} new album(s))")
        if m.Subsonic(client="auto-library").rescan(_logger) and RETIRED:
            try:
                library_cleanup.repair_playlists(_logger)
            except Exception as e:
                log(f"Playlist repair failed: {e}", "WARNING")

    if fetch_failed:
        log('Scrobble fetch failed: last_check_time NOT advanced, so these plays are counted on the next good run',
            'WARNING')
    else:
        set_last_check_time(current_time)
    log('='*60)
    log('Complete')
    log('='*60)
    return 0

if __name__ == '__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        log('Interrupted', 'WARNING')
        sys.exit(1)
    except Exception as e:
        log(f'Fatal error: {e}', 'ERROR')
        import traceback
        log(traceback.format_exc(), 'ERROR')
        sys.exit(1)
