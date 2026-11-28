"""Database access: a few reused connections to Neon's pooler, results returned as pandas
DataFrames, with an in-process cache kept current by a background refresh."""
import gc
import threading
import time
from decimal import Decimal

import pandas as pd

from . import config

_cache = {}
_lock = threading.Lock()


def _connect():
    import psycopg  # psycopg 3
    kw = {k: v for k, v in config.PG.items() if v}
    missing = [k for k in ("host", "dbname", "user", "password") if not kw.get(k)]
    if missing:
        raise RuntimeError(f"Database settings missing: {', '.join('PG' + m.upper() for m in missing)}. "
                           "Copy backend/.env.example to backend/.env and fill it in.")
    kw.setdefault("connect_timeout", 20)
    # keep long-running queries alive across networks that drop quiet connections
    kw.update(keepalives=1, keepalives_idle=30, keepalives_interval=10, keepalives_count=5)
    conn = psycopg.connect(**kw)
    # numeric columns arrive as floats (parsed in C) instead of Decimal objects that had to be
    # converted one by one afterwards; amounts are rounded to 4 decimals for display anyway
    from psycopg.types.numeric import FloatLoader
    conn.adapters.register_loader("numeric", FloatLoader)
    return conn


# At most DB_MAX_CONCURRENT queries run at once. A page asks for many KPIs together; without
# this, they all hit Neon in parallel and a small compute can drop connections
# ("SSL connection has been closed unexpectedly").
_db_slots = threading.BoundedSemaphore(max(1, config.DB_MAX_CONCURRENT))


FETCH_CHUNK = 20000


def _compact_column(values, shared):
    """Memory saver for one column: repeated strings (customer, ledger, route names...) share
    one object instead of one copy per row, and Decimal amounts become floats. 5 years of
    rows otherwise need several times more RAM than the 1 GB container has."""
    first = next((v for v in values if v is not None), None)
    if isinstance(first, Decimal):
        return [float(v) if v is not None else None for v in values]
    if isinstance(first, str):
        return [shared.setdefault(v, v) if isinstance(v, str) else v for v in values]
    return list(values)


# Opening a connection to Neon (TCP + TLS + SCRAM, across regions) costs ~2 s, more than
# most queries take to run, so idle connections are kept for reuse for a short while.
POOL_IDLE_SECONDS = 120
_pool = []                 # idle connections: (conn, last used)
_pool_lock = threading.Lock()


def _close(conn):
    try:
        conn.close()
    except Exception:
        pass


def _get_conn():
    """(connection, reused?) — an idle pooled connection if one is fresh enough, else a new one."""
    now = time.time()
    stale = []
    conn = None
    with _pool_lock:
        while _pool:
            c, at = _pool.pop()
            if now - at < POOL_IDLE_SECONDS and not c.closed:
                conn = c
                break
            stale.append(c)
    for c in stale:
        _close(c)
    return (conn, True) if conn else (_connect(), False)


def _put_conn(conn):
    from psycopg.pq import TransactionStatus
    if conn.closed or conn.info.transaction_status != TransactionStatus.IDLE:
        _close(conn)
        return
    with _pool_lock:
        _pool.append((conn, time.time()))


def _query_once(sql, params):
    import psycopg
    conn, reused = _get_conn()
    try:
        return _run_query(conn, sql, params)
    except psycopg.OperationalError:
        if not reused:
            raise
    # the pooled connection had been dropped (idle timeout, network): once more on a new one
    return _run_query(_connect(), sql, params)


def _run_query(conn, sql, params):
    ok = False
    try:
        df = _fetch_df(conn, sql, params)
        conn.rollback()  # read-only: end the transaction so the connection can be reused
        ok = True
        return df
    finally:
        _put_conn(conn) if ok else _close(conn)


def _fetch_df(conn, sql, params):
    with conn.cursor() as cur:
        if config.PG_SCHEMA and config.PG_SCHEMA != "public":
            # set inside the same transaction: Neon's pooler does not accept startup options
            from psycopg import sql as psql
            cur.execute(psql.SQL("SET LOCAL search_path TO {}").format(psql.Identifier(config.PG_SCHEMA)))
        if config.PG_DISABLE_NESTLOOP:
            # The outstanding/payable views underestimate one join (1 row instead of ~1,600) and
            # the planner then picks a nested loop that takes 9-16 s; without nested loops the
            # same rows come back in ~1 s. Affects only this read transaction.
            cur.execute("SET LOCAL enable_nestloop = off")
        cur.execute(sql, params or {})
        cols = [d.name for d in cur.description]
        shared = [{} for _ in cols]
        data = [[] for _ in cols]
        while True:  # read in chunks so raw rows never all sit in memory at once
            rows = cur.fetchmany(FETCH_CHUNK)
            if not rows:
                break
            for i, values in enumerate(zip(*rows)):
                data[i].extend(_compact_column(values, shared[i]))
            del rows
    df = pd.DataFrame({c: pd.Series(d, dtype=object) for c, d in zip(cols, data)}, columns=cols)
    return df.infer_objects()


def query_df(sql: str, params=None) -> pd.DataFrame:
    """Run a read-only query. Dropped connections (Neon waking up, network blips) are retried."""
    import psycopg
    attempts = max(1, config.DB_RETRIES + 1)
    with _db_slots:
        for i in range(attempts):
            try:
                return _query_once(sql, params)
            except psycopg.OperationalError as e:
                if i == attempts - 1:
                    raise
                wait = 2 * (i + 1)
                print(f"database connection failed ({e}); retrying in {wait}s")
                time.sleep(wait)


def execute(sql: str, params=None):
    """Run a statement on the dashboard's own tables (login accounts) and commit. Returns the
    rows as dicts when the statement returns any. The Tally views are only ever read.
    Dropped connections are retried; callers use statements that are safe to repeat."""
    import psycopg
    from psycopg.rows import dict_row
    attempts = max(1, config.DB_RETRIES + 1)
    with _db_slots:
        for i in range(attempts):
            conn, reused = _get_conn()
            try:
                with conn.cursor(row_factory=dict_row) as cur:
                    cur.execute(sql, params)
                    rows = cur.fetchall() if cur.description else []
                conn.commit()
            except psycopg.OperationalError as e:
                _close(conn)
                if i == attempts - 1:
                    raise
                if not reused:
                    print(f"database connection failed ({e}); retrying")
                    time.sleep(2 * (i + 1))
                continue
            except Exception:
                _close(conn)
                raise
            _put_conn(conn)
            return rows


_key_load_locks = {}
_ctx = threading.local()   # .fresh_after: set while a refresh pass runs in this thread
warm_status = {"running": False, "last_done": None, "seconds": None, "error": None, "cycles": 0,
               "mode": None, "started": None}
data_version = 0           # bumps whenever a cached frame is reloaded; KPI results are keyed on it


def _fresh(hit, ttl):
    if not hit:
        return False
    fresh_after = getattr(_ctx, "fresh_after", None)
    if fresh_after is not None:      # refresh pass: reload anything loaded before the pass threshold
        return hit[0] >= fresh_after
    if warm_status["cycles"] > 0:    # the background refresh keeps data current, so a dashboard
        return True                  # request never waits on the database once data is loaded
    return time.time() - hit[0] < ttl


def cached(key, fn, ttl=None):
    """Return fn() from cache if fresh. Concurrent requests for the same key wait for one load
    instead of each running the same query."""
    global data_version
    ttl = config.CACHE_TTL_SECONDS if ttl is None else ttl
    with _lock:
        hit = _cache.get(key)
        if _fresh(hit, ttl):
            return hit[1]
        klock = _key_load_locks.setdefault(key, threading.Lock())
    with klock:
        with _lock:  # another request may have loaded it while we waited
            hit = _cache.get(key)
            if _fresh(hit, ttl):
                return hit[1]
            if hit and getattr(_ctx, "fresh_after", None) is not None:
                # Refresh pass: let the old frame go before building the new one, so the two
                # never sit in memory together (the 1 GB container has no room for that).
                # Pages are answered from the KPI results meanwhile, not from these frames.
                del _cache[key]
                hit = None
        now = time.time()
        val = fn()
        with _lock:
            _cache[key] = (now, val)
            data_version += 1
        return val


_memo = {}
_memo_lock = threading.Lock()


def memo(fn):
    """Cache an intermediate result shared by several KPIs (e.g. settlements, payment stats,
    risk scores) until the data or the day changes. DataFrames are handed out as copies,
    since some callers add columns to what they get back."""
    import functools
    from datetime import date

    @functools.wraps(fn)
    def wrapper(*args, **kw):
        key = (fn.__module__, fn.__qualname__, args, tuple(sorted(kw.items())))
        stamp = (data_version, date.today())
        with _memo_lock:
            hit = _memo.get(key)
            klock = None if hit and hit[0] == stamp else _key_load_locks.setdefault(("memo",) + key, threading.Lock())
        if klock:
            with klock:
                with _memo_lock:
                    hit = _memo.get(key)
                if not (hit and hit[0] == stamp):
                    hit = (stamp, fn(*args, **kw))
                    with _memo_lock:
                        for k in [k for k, v in _memo.items() if v[0] != stamp]:
                            del _memo[k]  # results from older data
                        _memo[key] = hit
        val = hit[1]
        return val.copy() if isinstance(val, pd.DataFrame) else val
    return wrapper


_refresh_lock = threading.Lock()


def loaded_at(key):
    """When the cached value for key was loaded (None if never)."""
    with _lock:
        hit = _cache.get(key)
    return hit[0] if hit else None


def refresh(loaders_list, fresh_after, full=False, before=None, after=None, mode="refresh"):
    """Reload, in this thread, every loader whose data was loaded before `fresh_after`.
    The previous data keeps answering requests until each new frame is swapped in, so
    the dashboard never goes blank. `full` re-reads all history instead of recent rows.
    `after` runs once the data is in (used to recompute the KPI results)."""
    with _refresh_lock:
        t0 = time.time()
        warm_status.update(running=True, error=None, mode=mode, started=time.strftime("%Y-%m-%dT%H:%M:%S"))
        if mode != "background" and mode != "startup":
            warm_status["queued"] = False  # the requested refresh has started
        if full:  # every history table read after this moment is a full read
            global _full_requested_at
            _full_requested_at = time.time()
        _ctx.fresh_after = fresh_after
        try:
            if before:  # e.g. read all the tables from the database in parallel
                try:
                    before(fresh_after)
                except Exception as e:
                    print(f"parallel read failed: {type(e).__name__}: {e}")
            t_read = time.time()
            for fn in loaders_list:
                try:
                    fn()
                    gc.collect()
                except Exception as e:  # keep going; the error shows on the page that needs it
                    warm_status["error"] = f"{getattr(fn, '__name__', fn)}: {type(e).__name__}: {e}"
                    print(f"background load failed: {warm_status['error']}")
        finally:
            _ctx.fresh_after = None
            if before and hasattr(before, "cleanup"):
                before.cleanup()
        t_proc = time.time()
        if after:
            try:
                after()
            except Exception as e:
                print(f"precompute failed: {type(e).__name__}: {e}")
        phases = {"database_read": round(t_read - t0, 1), "processing": round(t_proc - t_read, 1),
                  "kpis": round(time.time() - t_proc, 1)}
        print(f"{mode} done: {phases}")
        warm_status.update(running=False, phases=phases, last_done=time.strftime("%Y-%m-%dT%H:%M:%S"),
                           seconds=round(time.time() - t0, 1), cycles=warm_status["cycles"] + 1)
        return warm_status


# ------------------------------------------------------------------ delta refresh
# The history tables (sales, bill-wise, purchases, ...) hold up to 5 years of rows. After the
# first full load, each refresh only re-reads rows dated on/after (last cutoff - overlap) and
# swaps them in. The overlap re-reads recent days so edits, cancellations and deletions of
# recent vouchers are picked up. Edits to older vouchers are picked up by "Full reload" (and,
# only if DELTA_FULL_RELOAD_HOURS > 0, automatically that often).
# Each table is also saved (to the database, see persist.py, or to RAW_CACHE_DIR on disk), so a
# restart or deploy continues from the saved data with a delta read instead of reading all
# history again.
_raw = {}
_full_requested_at = 0.0   # set by "Full reload": tables last fully read before this are re-read
_save_locks = {}
_raw_lock = threading.Lock()
_key_locks = {}
refresh_log = {}


def _key_lock(key):
    with _raw_lock:
        return _key_locks.setdefault(key, threading.Lock())


_SAVE_FORMAT = 1


def _saved_path(key):
    return config.RAW_CACHE_DIR / f"{key}.pkl" if config.RAW_CACHE_DIR else None


def _load_saved(key, sql):
    """The table as saved by an earlier run of the server (disk if RAW_CACHE_DIR is set, else
    the database snapshot, see persist.py), or None."""
    path = _saved_path(key)
    if path is None:
        from . import persist
        if not persist.enabled():
            return None
        try:
            return persist.load_raw(key, sql)
        except Exception as e:
            print(f"{key}: snapshot not usable ({type(e).__name__}: {e}); reading in full")
            return None
    if not path.exists():
        return None
    import pickle
    try:
        with open(path, "rb") as f:  # written by _save below, never from outside
            entry = pickle.load(f)
        if entry.get("format") != _SAVE_FORMAT:
            return None
        print(f"{key}: continuing from saved data ({len(entry['df'])} rows, read up to {entry['cutoff']})")
        return entry
    except Exception as e:
        print(f"{key}: saved data not usable ({type(e).__name__}: {e}); reading in full")
        return None


_snapshot_lock = threading.Lock()  # one snapshot upload at a time (memory, bandwidth)


def _save_in_background(key, entry, full):
    """Keep a copy of the table without holding up the refresh (frames are never modified in
    place, so the copy stays valid while it is written). To disk when RAW_CACHE_DIR is set,
    else to the database: after every full read, and otherwise every RAW_SNAPSHOT_HOURS."""
    path = _saved_path(key)
    if path is None:
        from . import persist
        due = full or time.time() - entry.get("saved_at", 0) > config.RAW_SNAPSHOT_HOURS * 3600
        if not persist.enabled() or not due:
            return
        entry["saved_at"] = time.time()  # do not queue it again while this upload runs

        def upload():
            with _snapshot_lock:
                try:
                    persist.save_raw(key, entry)
                except Exception as e:
                    entry["saved_at"] = 0  # try again after the next refresh
                    print(f"could not save {key} snapshot: {type(e).__name__}: {e}")

        threading.Thread(target=upload, name=f"snapshot-{key}", daemon=True).start()
        return

    def run():
        import os
        import pickle
        with _raw_lock:
            lock = _save_locks.setdefault(key, threading.Lock())
        with lock:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(".tmp")
                with open(tmp, "wb") as f:
                    pickle.dump({**entry, "format": _SAVE_FORMAT}, f, protocol=pickle.HIGHEST_PROTOCOL)
                os.replace(tmp, path)  # a crash mid-write never leaves a half-written file
            except Exception as e:
                print(f"could not save {key} to disk: {type(e).__name__}: {e}")

    threading.Thread(target=run, name=f"save-{key}", daemon=True).start()


def delta_query(key: str, sql: str, params: dict, date_col: str) -> pd.DataFrame:
    """Run `sql` (which must filter `<date> >= %(start)s`) incrementally. Returns the full raw
    frame from params['start'] onwards, fetching only the recent part when possible."""
    start = pd.Timestamp(params["start"])
    with _key_lock(key):
        with _raw_lock:
            prev = _raw.get(key)
        if prev is None:
            prev = _load_saved(key, sql)
        now = time.time()
        every = config.DELTA_FULL_RELOAD_HOURS * 3600   # 0 = never automatically
        auto_full = bool(prev) and every > 0 and now - prev["full_at"] > every
        full = (prev is None or not config.DELTA_ENABLED or prev["sql"] != sql
                or prev["full_at"] < _full_requested_at    # "Full reload" was pressed
                or prev.get("start", start) > start          # history now reaches further back
                or auto_full)
        t0 = time.time()

        def parse(col):  # kept with the frame so old rows are parsed once, not on every refresh
            return pd.to_datetime(col, errors="coerce").reset_index(drop=True)

        if full:
            df = query_df(sql, params)
            dates = parse(df[date_col])
            full_at, fetched = now, len(df)
        else:
            cutoff = max(start, prev["cutoff"] - pd.Timedelta(days=config.DELTA_OVERLAP_DAYS))
            new = query_df(sql, {**params, "start": cutoff.date()})
            keep = ((prev["dates"] < cutoff) & (prev["dates"] >= start)).to_numpy()
            old, old_dates = prev["df"][keep], prev["dates"][keep]
            df = pd.concat([old, new], ignore_index=True) if len(new) else old.reset_index(drop=True)
            dates = pd.concat([old_dates, parse(new[date_col])], ignore_index=True) if len(new) \
                else old_dates.reset_index(drop=True)
            full_at, fetched = prev["full_at"], len(new)
        max_date = dates.max() if len(dates) else pd.NaT
        today = pd.Timestamp.today().normalize()
        cutoff = min(max_date, today) if pd.notna(max_date) else start
        with _raw_lock:
            _raw[key] = entry = {"df": df, "dates": dates, "cutoff": cutoff, "full_at": full_at, "sql": sql,
                                 "start": start, "saved_at": 0 if full else prev.get("saved_at", 0)}
            refresh_log[key] = {"mode": "full" if full else "delta", "rows_fetched": fetched,
                                "rows_total": len(df), "seconds": round(time.time() - t0, 2),
                                "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                                "cutoff": None if pd.isna(cutoff) else str(cutoff.date())}
        _save_in_background(key, entry, full)
        return df  # callers never modify it in place (clean_frame copies first)


def ping():
    df = query_df("select current_database() as db, now() as server_time")
    return df.iloc[0].to_dict()


def start_warmer(loaders_list, before=None, after=None):
    """Load the data right after start-up and refresh it in the background, so dashboard
    requests are answered from memory instead of waiting on the database (which can take
    longer than the hosting platform's request timeout on the first load). Each cycle
    reloads data older than CACHE_TTL - interval, so nothing shown is older than CACHE_TTL."""
    interval = config.WARM_INTERVAL_SECONDS
    if interval <= 0:
        return
    max_age = max(60, config.CACHE_TTL_SECONDS - interval)

    def loop():
        while True:
            refresh(loaders_list, fresh_after=time.time() - max_age, before=before, after=after,
                    mode="startup" if warm_status["cycles"] == 0 else "background")
            time.sleep(interval)

    threading.Thread(target=loop, name="data-warmer", daemon=True).start()
