"""One list of API routes, used by FastAPI (main.py). Each handler takes the query-string
dict and returns a JSON-safe structure."""
import json
import threading
import time
from datetime import date

from . import config, db, loaders, persist
from .kpi import cash, control, customers, forecast, margin, payables, production, receivables, sales
from .util import clean


def _i(q, k, d):
    try:
        return int(q.get(k, d))
    except (TypeError, ValueError):
        return d


def _f(q, k, d):
    try:
        return float(q.get(k, d))
    except (TypeError, ValueError):
        return d


def _d(q, k):
    v = q.get(k)
    return v if v else None


def meta(q):
    c = loaders.companies()
    return {"current_company": loaders.current_company(), "as_of": loaders.data_as_of(),
            "today": date.today(), "demo_mode": bool(config.DEMO_EXCEL),
            "companies": c, "families": config.FORECAST_FAMILIES, "refresh": db.refresh_log,
            "loading": db.warm_status, "restored": restored,
            "settings": {"kg_per_litre": config.KG_PER_LITRE, "route_field": config.DIM_ROUTE,
                         "city_field": config.DIM_CITY, "agent_field": config.DIM_AGENT, "zone_field": config.DIM_ZONE,
                         "history_years": config.HISTORY_YEARS, "company_filter": config.COMPANY_INCLUDE_REGEX}}


def health(q):
    if config.DEMO_EXCEL:
        return {"ok": True, "source": "demo excel", "file": config.DEMO_EXCEL}
    return {"ok": True, "source": "postgres", **db.ping()}


def clear_cache(q):
    """Start a data refresh in the background and return at once. The dashboard keeps
    showing the current figures and polls /api/refresh/status until it is done."""
    full = str(q.get("full", "")).lower() in ("1", "true", "yes")
    # A refresh already running may have read the database before this click, so queue
    # another one: db.refresh runs them one after the other.
    if not db.warm_status.get("queued"):
        db.warm_status["queued"] = True
        threading.Thread(target=refresh_data, kwargs={"full": full}, name="manual-refresh", daemon=True).start()
    return {"ok": True, "full": full, "started": True, "status": db.warm_status}


def refresh_status(q):
    return {"status": db.warm_status, "refresh": db.refresh_log, "read_seconds": loaders.read_seconds}


ROUTES = {
    "/api/meta": meta,
    "/api/health": health,
    "/api/cache/clear": clear_cache,
    "/api/refresh/status": refresh_status,
    # sales
    "/api/sales/overview": lambda q: sales.overview(_d(q, "as_of")),
    "/api/sales/realisation": lambda q: sales.realisation(_d(q, "start"), _d(q, "end")),
    "/api/sales/mix": lambda q: sales.mix(_d(q, "start"), _d(q, "end")),
    "/api/sales/dimension": lambda q: sales.by_dimension(q.get("dim", "route"), _d(q, "start"), _d(q, "end")),
    "/api/sales/top-customers": lambda q: sales.top_customers(_d(q, "start"), _d(q, "end"), _i(q, "n", 20)),
    "/api/sales/forecast": lambda q: forecast.sales_forecast(_i(q, "horizon", 12), q.get("measure", "net_sales"), _d(q, "as_of")),
    "/api/sales/lapsed": lambda q: customers.lapsed(_d(q, "as_of")),
    "/api/sales/call-list": lambda q: customers.call_list(_d(q, "as_of")),
    "/api/sales/rfm": lambda q: customers.rfm(_i(q, "months", 12), _d(q, "as_of")),
    "/api/sales/churn": lambda q: customers.churn(_d(q, "as_of")),
    "/api/sales/festivals": lambda q: forecast.festival_effect(_d(q, "as_of")),
    "/api/sales/elasticity": lambda q: forecast.elasticity(_d(q, "as_of")),
    "/api/sales/cross-sell": lambda q: customers.cross_sell(_d(q, "as_of")),
    "/api/sales/returns": lambda q: sales.returns_rate(_d(q, "start"), _d(q, "end")),
    "/api/sales/route-productivity": lambda q: sales.route_productivity(_i(q, "days", 90), _d(q, "end")),
    # receivables
    "/api/receivables/summary": lambda q: receivables.summary(_d(q, "as_of")),
    "/api/receivables/days-to-pay": lambda q: receivables.days_to_pay(_d(q, "as_of")),
    "/api/receivables/collections": lambda q: receivables.collections_vs_billing(_d(q, "as_of")),
    "/api/receivables/risk": lambda q: receivables.risk(_d(q, "as_of")),
    "/api/receivables/expected": lambda q: receivables.expected_collections(_d(q, "as_of"), _i(q, "weeks", 4)),
    "/api/receivables/predicted-dates": lambda q: receivables.predicted_dates(_d(q, "as_of")),
    "/api/receivables/priority": lambda q: receivables.priority(_d(q, "as_of")),
    "/api/receivables/credit": lambda q: receivables.credit_suggestions(_d(q, "as_of")),
    # payables
    "/api/payables/summary": lambda q: payables.summary(_d(q, "as_of")),
    "/api/payables/days-to-pay": lambda q: payables.days_to_pay(_d(q, "as_of")),
    "/api/payables/concentration": lambda q: payables.concentration(_d(q, "as_of")),
    "/api/payables/schedule": lambda q: payables.payment_schedule(_d(q, "as_of"), _f(q, "cash", None) if q.get("cash") else None),
    # cash
    "/api/cash/forecast": lambda q: cash.cash_forecast(_d(q, "as_of"), _i(q, "weeks", 13), _f(q, "opening", 0.0),
                                                       _f(q, "other", 0.0), q.get("scenario", "last_year")),
    # margin
    "/api/margin/spread": lambda q: margin.gross_spread(_d(q, "as_of")),
    "/api/margin/orders": lambda q: margin.order_book(_d(q, "as_of")),
    "/api/margin/supplier-rates": lambda q: margin.supplier_rates(_d(q, "as_of")),
    "/api/margin/buy-timing": lambda q: margin.buy_timing(_d(q, "as_of")),
    # production
    "/api/production/volume": lambda q: production.packed_volume(_d(q, "as_of"), _i(q, "days", 90)),
    "/api/production/loss": lambda q: production.packing_loss(_d(q, "as_of"), _i(q, "days", 90)),
    "/api/production/packaging": lambda q: production.packaging_per_unit(_d(q, "as_of"), _i(q, "days", 90)),
    "/api/production/vs-sales": lambda q: production.production_vs_sales(_d(q, "as_of"), _i(q, "days", 90)),
    "/api/production/plan": lambda q: production.packing_plan(_d(q, "as_of")),
    # control
    "/api/control/rate-outliers": lambda q: control.rate_outliers(_d(q, "as_of")),
    "/api/control/backdated": lambda q: control.backdated(_d(q, "as_of")),
    "/api/control/packing-loss": lambda q: control.abnormal_packing_loss(_d(q, "as_of")),
}


def _compute(path, query):
    """Run a route and return (status, body)."""
    fn = ROUTES.get(path)
    if fn is None:
        return 404, {"error": f"Unknown endpoint {path}"}
    try:
        return 200, clean(fn(dict(query)))
    except Exception as e:  # surface the reason in the dashboard instead of a blank panel
        import traceback
        traceback.print_exc()
        return 500, {"error": f"{type(e).__name__}: {e}"}


# ------------------------------------------------------------------ KPI result cache
# A KPI is computed once per data version (and day) and served from memory as ready JSON
# bytes until the data changes. After each data refresh, `precompute` rebuilds the default
# view of every page plus anything requested in the last hour, so pages open instantly.
# A request that finds a result from older data gets that result at once while the new
# one is computed in the background; only a never-seen request waits for the computation.
UNCACHED = {"/api/meta", "/api/health", "/api/cache/clear", "/api/refresh/status"}
IGNORED_PARAMS = {"t", "r"}  # cache-busting params the dashboard adds
KEEP_SECONDS = 3600          # keep recomputing a non-default request for this long after its last use
MAX_ENTRIES = 400

# What each page asks for when it opens (keep in step with frontend/src/pages/*.jsx and
# PAGE_REQUESTS in frontend/src/App.jsx). A refresh is done once these are rebuilt.
_WITH_PARAMS = {"/api/sales/dimension", "/api/sales/forecast", "/api/sales/rfm", "/api/cash/forecast",
                "/api/production/volume", "/api/production/loss", "/api/production/packaging",
                "/api/production/vs-sales"}
PAGE_DEFAULTS = [(p, {}) for p in ROUTES if p not in UNCACHED and p not in _WITH_PARAMS] + [
    ("/api/sales/dimension", {"dim": "route"}),
    ("/api/sales/forecast", {"horizon": "12", "measure": "net_sales"}),
    ("/api/sales/rfm", {"months": "12"}),
    ("/api/cash/forecast", {"opening": "0", "other": "0", "scenario": "last_year"}),
] + [(f"/api/production/{p}", {"days": "90"}) for p in ("volume", "loss", "packaging", "vs-sales")]
# Other choices on those pages, rebuilt in the background right after a refresh.
ALTERNATIVES = [("/api/sales/dimension", {"dim": d}) for d in ("city", "agent", "zone")] + [
    ("/api/sales/forecast", {"horizon": "12", "measure": "kg"}),
    ("/api/sales/rfm", {"months": "36"}),
    ("/api/cash/forecast", {"opening": "0", "other": "0", "scenario": "five_year"}),
] + [(f"/api/production/{p}", {"days": d}) for p in ("volume", "loss", "packaging", "vs-sales") for d in ("30", "365")]
DEFAULT_REQUESTS = PAGE_DEFAULTS + ALTERNATIVES
_PRIORITY = {"/api/sales/overview": 0, "/api/sales/realisation": 1, "/api/sales/mix": 2}  # first page first

# Results saved by an earlier run (persist.py) are loaded at start-up with version RESTORED:
# they answer pages at once and are replaced by fresh ones after the first data load.
RESTORED = -1
restored = {"count": 0, "saved_at": None, "seconds": None}
_dirty = False          # results changed since they were last saved
_results = {}           # key -> {"version", "day", "status", "body" (JSON bytes), "used"}
_results_lock = threading.Lock()
_key_locks = {}
_pending = set()        # keys queued for background recomputation
_queue = []
_queue_cv = threading.Condition()


def _norm(query):
    return tuple(sorted((k, str(v)) for k, v in dict(query).items() if k not in IGNORED_PARAMS and v not in (None, "")))


def _stamp():
    return db.data_version, date.today().isoformat()


def _store(key, status, body, stamp):
    global _dirty
    payload = json.dumps(body, separators=(",", ":"), ensure_ascii=False, default=str).encode()
    with _results_lock:
        _dirty = True
        old = _results.get(key)
        _results[key] = {"version": stamp[0], "day": stamp[1], "status": status, "body": payload,
                         "used": old["used"] if old else time.time(), "at": time.time()}
        if len(_results) > MAX_ENTRIES:  # drop the least recently used
            for k, _ in sorted(_results.items(), key=lambda kv: kv[1]["used"])[:len(_results) - MAX_ENTRIES]:
                _results.pop(k, None)
    return payload


def _compute_and_store(path, q):
    key = (path, q)
    with _results_lock:
        klock = _key_locks.setdefault(key, threading.Lock())
    with klock:
        stamp = _stamp()
        with _results_lock:
            e = _results.get(key)
        if e and (e["version"], e["day"]) == stamp:  # someone computed it while we waited
            return e["status"], e["body"]
        status, body = _compute(path, dict(q))
        if status == 500:  # do not keep errors: the next request tries again
            return status, json.dumps(body, default=str).encode()
        return status, _store(key, status, body, stamp)


def _worker():
    while True:
        with _queue_cv:
            while not _queue:
                _queue_cv.wait()
            key = _queue.pop(0)
        try:
            _compute_and_store(*key)
        except Exception as e:
            print(f"background KPI computation failed for {key}: {e}")
        finally:
            with _queue_cv:
                _pending.discard(key)


def _enqueue(key):
    with _queue_cv:
        if key in _pending:
            return
        _pending.add(key)
        _queue.append(key)
        _queue_cv.notify()


threading.Thread(target=_worker, name="kpi-recompute", daemon=True).start()


def respond(path, query):
    """Answer a route as (status, JSON bytes), from the result cache when possible."""
    if path not in ROUTES:
        return 404, json.dumps({"error": f"Unknown endpoint {path}"}).encode()
    q = _norm(query)
    if path in UNCACHED:
        status, body = _compute(path, dict(q))
        return status, json.dumps(body, separators=(",", ":"), ensure_ascii=False, default=str).encode()
    key = (path, q)
    with _results_lock:
        e = _results.get(key)
        if e:
            e["used"] = time.time()
    if e:
        if (e["version"], e["day"]) != _stamp():
            # newer data: recompute in the background, answer now. A result restored from the
            # last run waits for the first data load (precompute then replaces it).
            if not (e["version"] == RESTORED and db.warm_status["cycles"] == 0):
                _enqueue(key)
        return e["status"], e["body"]
    return _compute_and_store(path, q)


def handle(path, query):
    """Answer a route as (status, JSON-safe dict); used by the Sheets export and tests."""
    status, body = respond(path, query)
    return status, json.loads(body)


def precompute():
    """Rebuild the page defaults for the current data (the caller waits for these), then
    queue the alternative views and anything used in the last hour for the background
    worker. Their old results are dropped first, so nobody is shown figures from before
    the refresh: a request that comes before the worker gets there computes the view itself."""
    t0 = time.time()
    core = [(p, _norm(q)) for p, q in PAGE_DEFAULTS]
    with _results_lock:
        extra = {(p, _norm(q)) for p, q in ALTERNATIVES} | {
            k for k, e in _results.items() if t0 - e["used"] < KEEP_SECONDS}
        extra -= set(core)
        for k in [k for k in _results if k not in extra and k not in core]:
            _results.pop(k, None)  # not used for an hour
    n = 0
    for key in sorted(core, key=lambda k: (_PRIORITY.get(k[0], 9), k)):
        with _results_lock:
            e = _results.get(key)
        if e and (e["version"], e["day"]) == _stamp():
            continue
        _compute_and_store(*key)
        n += 1
    queued = 0
    for key in sorted(extra):
        with _results_lock:
            e = _results.get(key)
            if e and (e["version"], e["day"]) == _stamp():
                continue
            _results.pop(key, None)
        _enqueue(key)
        queued += 1
    print(f"precomputed {n} page views in {time.time() - t0:.1f}s; {queued} more queued")
    _save_when_idle()


def restore_results():
    """Load the results saved by the previous run, so pages open at once after a restart."""
    if not persist.enabled():
        return
    t = time.time()
    try:
        items = persist.load_results()
    except Exception as e:
        print(f"saved page figures not loaded: {type(e).__name__}: {e}")
        return
    day, now = date.today().isoformat(), time.time()
    with _results_lock:
        for k, status, body, _ in items:
            key = persist.parse_result_key(k)
            if key not in _results:
                _results[key] = {"version": RESTORED, "day": day, "status": status, "body": body, "used": now,
                                 "at": now}
    if items:
        restored.update(count=len(items), saved_at=max(s for *_, s in items).isoformat(timespec="seconds"),
                        seconds=round(time.time() - t, 1))
    print(f"restored {len(items)} saved page views in {time.time() - t:.1f}s")


_save_lock = threading.Lock()


def _save_when_idle():
    """Save the current results (persist.py) once the background worker has finished."""
    if not persist.enabled() or not _save_lock.acquire(blocking=False):
        return

    def run():
        global _dirty
        try:
            for _ in range(300):  # up to 10 minutes
                with _queue_cv:
                    if not _pending:
                        break
                time.sleep(2)
            version = db.data_version
            with _results_lock:
                if not _dirty:
                    return
                items = [(persist.result_key(*k), e["status"], e["body"]) for k, e in _results.items()
                         if e["version"] == version and e["status"] == 200]
                _dirty = False
            if items:
                t = time.time()
                persist.save_results(items)
                print(f"saved {len(items)} page views in {time.time() - t:.1f}s")
        except Exception as e:
            _dirty = True
            print(f"could not save page figures: {type(e).__name__}: {e}")
        finally:
            _save_lock.release()

    threading.Thread(target=run, name="save-results", daemon=True).start()


def refresh_data(full=False):
    """Re-read the database now (recent rows, or all history when full) and rebuild the
    KPI results. Old results keep being served until the new ones are ready."""
    return db.refresh(loaders.ALL, fresh_after=time.time(), full=full, before=loaders.prefetch_raw, after=precompute,
                      mode="full reload" if full else "refresh")


# ------------------------------------------------------------------ web / engine split (ROLE)
def changes(since: float):
    """Engine: results stored after `since` (engine clock), plus the list of all current keys
    so the web role can drop views the engine has let go. Read by the web role's sync."""
    now = time.time()
    with _results_lock:
        keys = [persist.result_key(*k) for k in _results]
        items = [[persist.result_key(*k), e["status"], e["body"].decode(), e["version"] == RESTORED]
                 for k, e in _results.items() if e.get("at", 0) > since]
    return {"now": now, "keys": keys, "items": items, "status": db.warm_status, "restored": restored}


def apply_changes(data: dict):
    """Web: take in what `changes` returned."""
    keep = {persist.parse_result_key(k) for k in data["keys"]}
    with _results_lock:
        for k, status, body, was_restored in data["items"]:
            key = persist.parse_result_key(k)
            old = _results.get(key)
            _results[key] = {"version": RESTORED if was_restored else 0, "day": date.today().isoformat(),
                             "status": status, "body": body.encode(),
                             "used": old["used"] if old else time.time(), "at": time.time()}
        for k in [k for k in _results if k not in keep]:
            _results.pop(k, None)
    db.warm_status.clear()
    db.warm_status.update(data.get("status") or {})
    restored.update(data.get("restored") or {})


def cached_result(path, query):
    """Web: (status, body) of a finished result held in memory, or None."""
    key = (path, _norm(query))
    with _results_lock:
        e = _results.get(key)
        if e:
            e["used"] = time.time()
            return e["status"], e["body"]
    return None
