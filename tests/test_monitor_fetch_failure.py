"""A failed Koito read must not look like "no new listens" (the cursor would move on and plays be lost)."""
import io
import json
import logging
import time
import urllib.error

import musiclib as m
import monitor


class Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def quiet_logger():
    """A real Logger with no handlers: main() can log freely without touching logs/monitor.log."""
    logger = logging.Logger("test")
    logger.propagate = False
    return logger


def test_koito_failure_returns_none_and_says_why(monkeypatch, tmp_path):
    key = tmp_path / "koito.key"
    key.write_text("s3cret\n")
    monkeypatch.setattr(m, "KOITO_API_KEY_FILE", str(key))

    def boom(req, timeout):
        assert req.get_header("Authorization") == "Token s3cret"   # the key goes to Koito and nowhere else
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b'{"error":"unauthorized"}'))

    lines = []
    monkeypatch.setattr(m.urllib.request, "urlopen", boom)
    monkeypatch.setattr(monitor, "_logger", quiet_logger())
    monkeypatch.setattr(monitor._logger, "error", lambda msg, *a: lines.append(msg % a if a else msg))
    assert monitor.fetch_recent_scrobbles(0) is None
    assert any("401" in line and "s3cret" not in line for line in lines)


def test_empty_history_is_empty_list(monkeypatch, tmp_path):
    (tmp_path / "koito.key").write_text("k\n")
    monkeypatch.setattr(m, "KOITO_API_KEY_FILE", str(tmp_path / "koito.key"))
    payload = json.dumps({"items": [], "total_record_count": 0, "items_per_page": 500, "has_next_page": False}).encode()
    monkeypatch.setattr(m.urllib.request, "urlopen", lambda req, timeout: Resp(payload))
    assert monitor.fetch_recent_scrobbles(0) == []


def test_main_advances_the_cursor_only_when_koito_answered(monkeypatch, tmp_path):
    """Koito down: last_check_time stays, so the next good run replays the window. Nothing new: it moves on."""
    class Checker:
        def load(self):
            pass

    def run(fetch_result):
        monkeypatch.setattr(monitor, "DATABASE_PATH", tmp_path / f"monitor-{fetch_result is None}.db")
        monkeypatch.setattr(monitor, "_logger", quiet_logger())
        monkeypatch.setattr(m, "ensure_library", lambda *a, **k: True)
        monkeypatch.setattr(monitor, "check_tiddl_patch", lambda: True)
        monkeypatch.setattr(monitor, "check_tiddl_auth", lambda: (True, None))
        monkeypatch.setattr(monitor, "LibraryChecker", Checker)
        monkeypatch.setattr(monitor, "retry_failed_downloads", lambda checker: 0)
        monkeypatch.setattr(monitor, "check_album_watch", lambda checker: 0)
        monkeypatch.setattr(monitor, "fetch_recent_scrobbles", lambda since: fetch_result)
        advanced = []
        monkeypatch.setattr(monitor, "set_last_check_time", advanced.append)
        assert monitor.main() == 0
        return advanced

    before = int(time.time())
    assert run(None) == []                      # failed read: cursor untouched
    advanced = run([])
    assert len(advanced) == 1 and before <= advanced[0] <= int(time.time())
