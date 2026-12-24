# Auto Library

**An autonomous, listening-driven music library.** Six systemd automations grow
and maintain a personal FLAC library (~880 albums, ~8,600 tracks) from what is
actually listened to — no manual downloading, no manual upkeep.

The system watches what you play (every play is scrobbled to [Koito](https://github.com/gabehf/Koito),
a self-hosted scrobble server) and downloads the albums that earn it
(3 plays), suggests a weekly list of new albums you pick from by replying on
ntfy, builds two
playlists on its own (one from Pitchfork's RSS), backfills lyrics nightly, and
keeps the library clean with audio-fingerprint dedup. Everything runs unattended
on a home server as user-level systemd timers, and recovers by itself from the
things that actually go wrong (unplugged drives, dead API tokens, upstream
bugs).

**Who it's for:** you already run [Navidrome](https://www.navidrome.org) and
scrobble to [Koito](https://github.com/gabehf/Koito) — this is the missing piece that
fills the library from what you actually listen to. (Last.fm is optional and
write-only: Navidrome can keep scrobbling there, but nothing here reads from it —
its API became Pro-only in December 2026.)

A real run from the homelab — environment checks, a retry of yesterday's
failures, then the weekly album-watch sweep (13 albums, each verified on disk
before being recorded):

![Terminal log of an auto-library run: albums downloaded and verified](docs/img/run.png)

```
Koito listens ──────► monitor.py ─► smart_download.py ─► tiddl ─► FLAC library ─► Navidrome
Koito top artists ──► discovery_recommendations.py ─► ntfy list ─► your reply ─► music_replies.py ─┘
Navidrome similar ──► discovery (new artists) · weekly_playlist.py (library only) ── playlist ◄──┤
Pitchfork RSS ──────► pitchfork_selects.py ─────────┘           playlists ◄───┤
LRCLIB ─────────────► fetch_lyrics.py (.lrc sidecars) ────────────────────────┤
fpcalc ─────────────► dedup_tool.py scan (findings only, never deletes)       │
                    shared core: musiclib.py — config, logs, ntfy, Subsonic,
                    Koito, similar artists, drive guard, Tidal token refresh
                    state: database/monitor.db (SQLite, WAL)   alerts: ntfy
```

Everything runs as **user-level systemd timers** (no sudo). Unit files are in
`systemd/` and symlinked into `~/.config/systemd/user/` by `systemd/install.sh`.

## What runs

| Timer | When | Script | Does |
|---|---|---|---|
| `auto-library` | every 6 h (00:10 06:10 12:10 18:10) | `monitor.py` | Listens (Koito) → any track played 3× gets its album downloaded. Retries failures, watches singles for full albums, alerts on auth problems and when the listening history can't be read. |
| `discovery` | Sun 06:00 | `automations/discovery_recommendations.py` | **Suggests, never downloads.** A numbered ntfy list of up to 10 albums (one per artist) from your 7-day top artists and artists similar to them — each checked on Tidal first: a real album (≥ 5 tracks, no remix/live releases), not already on disk, not skipped last week. |
| `music-replies` (service) | always on | `automations/music_replies.py` | Reads your reply in the `music` topic — `1,3,5`, `2-4`, `all`, `none` — and downloads the picked albums (shared download lock, verified on disk, Navidrome rescanned). |
| `recommendations` | Sun 07:00 | `automations/weekly_playlist.py` | Navidrome playlist **Weekly Discoveries**: 25 unplayed tracks by artists similar to what you played this week. |
| `pitchfork-selects` | daily 07:30 | `automations/pitchfork_selects.py` | Finds the week's *Pitchfork Selects* article (RSS), downloads missing albums, builds playlist **Pitchfork Selects YYYY-MM-DD**. Each article is processed once. |
| `lyrics` | daily 03:00 | `automations/fetch_lyrics.py` | Fetches `.lrc` sidecars from LRCLIB for tracks without lyrics, newest first (400/run). Remembers misses. |
| `dedup-scan` | Mon 04:00 | `library_cleanup.py verify --changed`, then `dedup_tool.py scan` | Re-downloads any file that no longer decodes, then fingerprints the library (`fpcalc`) and records audio-identical duplicates for review. |

All scripts share `musiclib.py` (config, rotating logs, ntfy, Subsonic API with
token auth, Navidrome DB access, Tidal token refresh, and the **music-drive
guard**: every automation aborts loudly if the library drive is not mounted or
readable instead of downloading into a dead mount).

## Built for the real world

- **Success is verified, not assumed.** `tiddl` exits 0 even when nothing was
  written (e.g. drive offline) — every downloader counts files on disk before
  recording a success.
- **The library drive is sometimes unplugged.** Automations detect that, skip
  the run *without advancing their last-checked timestamp*, and send one ntfy
  alert per 6 h. Nothing is missed; everything resumes when it is plugged back
  in.
- **Upstream bugs are detected, not suffered.** `tiddl`'s `exceptions.py` needs
  a local `**kwargs` patch (upstream #351); `monitor.py` verifies it every run
  and alerts if a pipx upgrade removed it.
- **Names don't match across services.** Tidal titles differ from the scrobbled
  ones (singles, deluxe editions, casing), so folder lookups are case-insensitive
  and fall back to the matched Tidal title.
- **One album, many spellings.** "Symphonie Fantastique",
  "Symphonie Fantastique op.14" and "Berlioz: Symphonie fantastique" are one
  Tidal album. Ownership is checked again against the album Tidal resolves to,
  so it is downloaded once.
- **A wrong album is worse than none.** No low-confidence fallback; a number in
  the requested title must be in the match ("Symphony No. 5" is never
  "No. 2"); composer prefixes ("Mendelssohn: …") don't make unrelated albums
  look alike.
- **"Not found" is checked against the library first.** A track filed under a
  collaborator (`Ninajirachi; BRUX`) or an old alias is recognised as owned
  instead of failing forever. A given-up album is reported once, not daily.
- **Singles retire themselves.** When an album arrives, a sibling single/EP
  folder whose every track is audio-identical (chromaprint) to an album track
  moves to the trash, and playlist entries pointing at it are re-pointed to the
  album copy. A remix single with the same title stays.
- **"FLAC" is checked, not trusted.** Since early 2026 Tidal's v1 stream
  endpoint hands out AAC 320 for CD-quality tracks, and tiddl saves it as
  `.m4a`. Every download goes through `tiddl_v2.py`, which asks Tidal's
  openapi v2 endpoint for the real FLAC instead. Tracks Tidal only has as AAC
  are tagged `SOURCE=Tidal AAC 320 (no lossless on Tidal)`;
  `scripts/upgrade_aac.py` finds and re-downloads older fake-FLAC albums.
  Check with `ffprobe` (codec), never the file extension.
- **One album stays one album.** Navidrome splits an album when its tracks
  disagree on date or album artist, so after every download each album folder
  gets one of each (`library_cleanup.py unify`).
- **Corrupt downloads are caught.** `tiddl` can exit 0 leaving FLACs whose
  frames don't decode; every downloader runs `flac -t` on what it fetched and
  re-downloads anything broken.
- **Nothing is deleted.** Every removal is a move to `music-trash/<date>/…` on
  the music drive (same filesystem: instant, can't fill the system disk) and is
  logged; `library_cleanup.py restore` puts it back.
- **Duplicates are classified, not deleted.** An audio-identical pair is not
  automatically waste — see the classification table below.
- **State survives everything** in `database/monitor.db` (SQLite, WAL): play
  counts, downloaded albums, failed downloads and retries, album watch list,
  lyrics attempts, fingerprints and dedup findings.

## Day to day

```bash
systemctl --user list-timers                     # what runs next
journalctl --user -u auto-library -n 50         # logs (also in logs/*.log, rotated)
systemctl --user start auto-library.service     # run one now
python3 monitor.py                               # or run directly

python3 automations/discovery_recommendations.py --dry-run
python3 automations/weekly_playlist.py --dry-run
python3 automations/pitchfork_selects.py --dry-run   # add --force to redo this week
python3 automations/fetch_lyrics.py --limit 20 --dry-run

python3 dedup_tool.py report                      # pairs grouped by kind
python3 dedup_tool.py report --kind same-album    # only the ones safe to reclaim
python3 dedup_tool.py trash <id>                  # move one copy to ~/music-trash (reversible)
python3 dedup_tool.py restore <path>
python3 dedup_tool.py purge --older-than 30d --yes

python3 library_cleanup.py singles [--apply]      # singles an album made redundant
python3 library_cleanup.py verify [--changed]     # files that don't decode -> re-download
python3 library_cleanup.py repair-playlists       # re-point entries whose file is gone
python3 library_cleanup.py trash "<folder>" --reason "..."
python3 library_cleanup.py restore "<Artist/Album>"
python3 library_cleanup.py list-trash
python3 library_cleanup.py unify [<folder>…]     # one date + album artist per album folder

python3 scripts/upgrade_aac.py --list             # albums whose "FLAC" files are really AAC
python3 scripts/patch_tiddl.py --check            # is the tiddl fix still applied?
```

Duplicate findings are classified, because an audio-identical pair is not
automatically waste:

| Kind | Meaning | Action |
|---|---|---|
| `same-album` | two copies of a track in one album folder, e.g. a clean and an `(Explicit)` rip | safe to trash |
| `shared-track` | the same recording on two releases by the artist, e.g. an album and its deluxe edition | keep both |
| `cross-artist` | the same recording under two artist folders | look before touching |

Only `same-album` counts toward the "reclaimable" figure in the ntfy summary.

Notifications go to ntfy topic `music` (dedup summary to `music-dedup`). The
`music` topic also takes your replies to the discovery list, so your ntfy user
(or anonymous access, if your phone subscribes without an account) needs write
access to it.

## Setup

Linux with systemd. You need your own paid Tidal account.

### 1. Prerequisites

- Python 3.10+ (system Python is fine)
- On the PATH: `fpcalc` (Chromaprint, for dedup), `ffmpeg`, `flac` (integrity
  checks), `docker` (Navidrome's DB is read with `docker exec … sqlite3`)
- [`tiddl`](https://github.com/oskvr37/tiddl) 2.8 via `pipx install tiddl`
  (it brings its own venv; `tiddl_v2.py` runs inside it)
- A [Navidrome](https://www.navidrome.org) server in a Docker container with
  your music folder mounted, and [Koito](https://github.com/gabehf/Koito)
  (Docker, ~50 MB) as the scrobble server: in Navidrome set
  `ListenBrainz.BaseURL` to Koito's `/apis/listenbrainz` and enable *Scrobble to
  ListenBrainz* in your user's personal settings with a Koito API key.

### 2. Get the code and configure

```bash
git clone https://github.com/saunalserver/auto-library ~/projects/auto-library
cd ~/projects/auto-library
./setup.sh          # checks the tools, writes .env, installs deps, patches tiddl
tiddl auth login    # once, in a browser; the token is refreshed automatically
```

`setup.sh` asks for these (or copy `.env.example` to `.env` and fill it in):

| Variable | What it's for | Where to get it |
|---|---|---|
| `KOITO_URL` / `KOITO_API_KEY_FILE` | Read your listens, top artists (monitor, discovery, weekly playlist) | Your Koito server and a file (mode 600) holding one of its API keys — Koito UI → your user → API keys. Nothing reads Last.fm any more. |
| `SUBSONIC_USER` / `SUBSONIC_PASS` | Playlist creation, library rescans, lyrics lookups via Navidrome's Subsonic API | The login of your **own Navidrome server** (Admin → Users). Any user with playlist permissions works. |
| `MUSIC_ROOT` | The library folder downloads go into | Same folder Navidrome scans. |
| `LIBRARY_MOUNT` | The drive the library is on. If it is not mounted, every automation skips its run instead of writing to the empty mountpoint. | `findmnt -T "$MUSIC_ROOT"`. **Empty** if the library is not on its own drive. |
| `NTFY_URL` (+ `NTFY_TOKEN`) | Notifications, and your replies to the discovery list | Any [ntfy](https://ntfy.sh) topic: self-hosted or ntfy.sh. The token only if your server requires auth. |

Other settings, with defaults, are in `.env.example` (Navidrome container name,
Subsonic URL, tiddl paths, dedup topic).

### 3. The tiddl fix

tiddl raises its own `ApiError(**response)`, which crashes with `TypeError` when
Tidal's error response has an extra key — and the download loop swallows that
per track, so albums come down incomplete with exit code 0. Upstream closed it
as wontfix ([#351](https://github.com/oskvr37/tiddl/issues/351)).
`scripts/patch_tiddl.py` adds `**kwargs` to the two constructors. `pipx upgrade`
undoes it; `monitor.py` checks every run and alerts on ntfy, then re-run the script.

### 4. Try it, then install the timers

```bash
python3 -m pytest tests     # 110 tests, no network or music needed
python3 monitor.py          # one run by hand
./systemd/install.sh        # user-level units + timers (no sudo)
systemctl --user list-timers
```

Cloned to `~/projects/auto-library`, the units are symlinked from `systemd/`;
anywhere else, `install.sh` writes copies with the real path. On a headless
server, `sudo loginctl enable-linger $USER` so the timers run while you are
logged out.

Then play a track 3 times and watch `journalctl --user -u auto-library`.

## Repo map

| Path | What |
|---|---|
| `musiclib.py` | Shared core: `.env` config, logs, ntfy, Subsonic client, Navidrome SQL, drive guard, tiddl token |
| `monitor.py` | The 6-hourly run: scrobbles → play counts → downloads, retries, album watch |
| `smart_download.py` | Finds the right Tidal album for an artist + title and downloads it |
| `tiddl_v2.py` | Download wrapper around tiddl that fetches real FLAC (see above) |
| `discovery_picks.py` | Parses discovery replies (`1,3,5`, `2-4`, `all`) and downloads the picks |
| `library_cleanup.py` | Singles retirement, verify/re-download, playlist repair, tag unify, trash/restore |
| `dedup_*.py` | Fingerprinting (`fpcalc`), duplicate classification, the `dedup_tool.py` CLI |
| `automations/` | The weekly/daily jobs: discovery, replies listener, playlists, Pitchfork, lyrics |
| `scripts/` | One-off maintenance (AAC upgrade, folder fixes) and `patch_tiddl.py` |
| `systemd/` | Unit files and `install.sh` |
| `tests/` | pytest suite; fixtures are generated tones, not real music |
| `database/`, `logs/` | Created at runtime, git-ignored |

## Tests

`tests/` covers the fragile parts: album-edition ranking, dedup classification
and scan logic, the monitor's tiddl patch check, Pitchfork article matching
(collaborations, punctuation variants), and a smoke test per automation. The
suite never sends notifications.

## License

[MIT](LICENSE)
