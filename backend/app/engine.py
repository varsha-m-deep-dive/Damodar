"""Web role (ROLE=web): the link to the engine.

The engine holds the data and computes every figure. The web role keeps a copy of the
finished figures in memory and refreshes it every ENGINE_SYNC_SECONDS over the app's private
network, so pages are answered without the engine. Anything else (refresh, status, a date
range nobody has asked for yet, the Sheets export) is passed to the engine.

If the engine is restarting, pages keep being answered from the copy (loaded from Spaces at
start-up), and status calls get the last answer the engine gave."""
import gzip
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import config

status = {"connected": False, "last_sync": None, "last_error": None, "syncs": 0}
_last_ok = {}           # (path, query) -> (status, body): last engine answer for status-type calls
_last_ok_lock = threading.Lock()


class EngineUnavailable(Exception):
    pass


def _headers(user=None, content_type=None):
    h = {"X-Internal-Token": config.INTERNAL_TOKEN or "", "Accept-Encoding": "gzip"}
    if user:
        h["X-Dashboard-User"] = json.dumps({k: user.get(k) for k in ("email", "name", "role")})
    if content_type:
        h["Content-Type"] = content_type
    return h


def call(method, path, query="", body=None, user=None, timeout=None):
    """Forward one request to the engine. Returns (status, body bytes, content type)."""
    if not config.ENGINE_URL:
        raise EngineUnavailable("ENGINE_URL is not set.")
    url = f"{config.ENGINE_URL}{path}" + (f"?{query}" if query else "")
    req = urllib.request.Request(url, data=body if method == "POST" else None, method=method,
                                 headers=_headers(user, "application/json" if method == "POST" else None))
    try:
        with urllib.request.urlopen(req, timeout=timeout or config.ENGINE_TIMEOUT_SECONDS) as r:
            data, code, ctype = r.read(), r.status, r.headers.get("Content-Type", "application/json")
            enc = r.headers.get("Content-Encoding")
    except urllib.error.HTTPError as e:
        data, code, ctype = e.read(), e.code, e.headers.get("Content-Type", "application/json")
        enc = e.headers.get("Content-Encoding")
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
        reason = getattr(e, "reason", e)
        raise EngineUnavailable("timed out" if isinstance(reason, TimeoutError) or "timed out" in str(reason) else str(reason))
    if enc == "gzip":
        data = gzip.decompress(data)
    return code, data, ctype


def forward(method, path, query="", body=None, user=None, remember=False, timeout=None):
    """call(), but for status-type GETs (remember=True) the last good answer is returned when
    the engine cannot be reached, so the dashboard keeps working through an engine restart.
    Remembered by path only: their query strings only carry cache-busting values."""
    key = path
    try:
        code, data, ctype = call(method, path, query, body, user, timeout)
    except EngineUnavailable as e:
        with _last_ok_lock:
            hit = _last_ok.get(key) if remember else None
        if hit:
            return hit
        msg = ("The data is still loading; this view appears in a minute." if "timed out" in str(e).lower() else
               "The data service is restarting; figures already loaded are still shown. Try again in a minute.")
        print(f"engine unavailable for {path}: {e}")
        return 503, json.dumps({"error": msg, "engine": False}).encode(), "application/json"
    if remember and code == 200:
        with _last_ok_lock:
            _last_ok[key] = (code, data, ctype)
    return code, data, ctype


def sync_once(since):
    from .api import apply_changes
    code, data, _ = call("GET", "/api/internal/results", urllib.parse.urlencode({"since": since}), timeout=60)
    if code != 200:
        raise EngineUnavailable(f"HTTP {code}: {data[:200]!r}")
    got = json.loads(data)
    apply_changes(got)
    return got["now"], len(got["items"])


def start_sync():
    """Copy finished figures from the engine every ENGINE_SYNC_SECONDS. The first sync takes
    everything; later ones only what changed."""
    def loop():
        since = 0.0
        while True:
            try:
                since, n = sync_once(since)
                if n or not status["connected"]:
                    print(f"engine sync: {n} page views updated")
                status.update(connected=True, last_sync=time.strftime("%Y-%m-%dT%H:%M:%S"), last_error=None,
                              syncs=status["syncs"] + 1)
            except Exception as e:
                if status["connected"] or status["last_error"] is None:
                    print(f"engine sync failed: {type(e).__name__}: {e}")
                status.update(connected=False, last_error=f"{type(e).__name__}: {e}")
                since = 0.0  # the engine may have restarted with a new clock / new results: take all
            time.sleep(max(1.0, config.ENGINE_SYNC_SECONDS))

    def keep_meta():  # a fresh copy of the sidebar's status, for when the engine restarts
        while True:
            try:
                forward("GET", "/api/meta", remember=True, timeout=30)
            except Exception:
                pass
            time.sleep(30)

    threading.Thread(target=loop, name="engine-sync", daemon=True).start()
    threading.Thread(target=keep_meta, name="engine-meta", daemon=True).start()
