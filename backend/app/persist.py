"""Durable copies of the server's in-memory state, kept in the dashboard's own schema
(AUTH_SCHEMA, default "dashboard") of the Postgres database, so a restart or deploy does not
start from nothing. The host's disk is replaced at every restart, so the database is the one
place that survives.

- kpi_results: the finished JSON answer of every page view (compressed). A restarted server
  loads them in a few seconds and answers pages at once, while fresh data loads behind them.
- raw_snapshots: each history table (5 years of sales, bill-wise, purchases, ...) as it was
  last read. A restarted server continues from it with a delta read of recent rows instead of
  reading all history again (minutes across regions).

Snapshots are pickled DataFrames. Each one is signed with HMAC-SHA256 (key from AUTH_SECRET)
and is only unpickled if the signature matches, so a row written by anything other than this
app is ignored. The Tally views are never written."""
import gzip
import hashlib
import hmac
import io
import json
import pickle
import threading
import time

from . import config, db

FORMAT = 1
_ready = False
_ready_lock = threading.Lock()


def enabled() -> bool:
    return bool(config.PERSIST_STATE and config.PG.get("host") and not config.DEMO_EXCEL)


def _schema():
    import re
    s = config.AUTH_SCHEMA
    if not re.fullmatch(r"[a-z_][a-z0-9_]*", s or ""):
        raise RuntimeError(f"AUTH_SCHEMA must be a plain lower-case name, not {s!r}.")
    return s


def _ensure():
    global _ready
    if _ready:
        return
    with _ready_lock:
        if _ready:
            return
        s = _schema()
        db.execute(f"""
            create schema if not exists {s};
            create table if not exists {s}.kpi_results (
                key      text primary key,
                status   integer not null,
                body     bytea not null,
                saved_at timestamptz not null default now()
            );
            create table if not exists {s}.raw_snapshots (
                key      text primary key,
                meta     jsonb not null,
                blob     bytea not null,
                sig      text not null,
                saved_at timestamptz not null default now()
            );
        """)
        _ready = True


def _sign_key() -> bytes:
    """AUTH_SECRET; without it (local development) a key derived from the database login."""
    if config.AUTH_SECRET:
        return config.AUTH_SECRET.encode()
    pg = config.PG
    return hashlib.sha256(f"snapshots|{pg.get('host')}|{pg.get('user')}|{pg.get('password')}".encode()).digest()


def _sign(blob: bytes) -> str:
    return hmac.new(_sign_key(), blob, hashlib.sha256).hexdigest()


# ------------------------------------------------------------------ KPI results
def save_results(items):
    """items: [(key, status, json_bytes)]. Replaces the stored set in one round trip."""
    _ensure()
    keys = [k for k, _, _ in items]
    db.execute(f"""
        with new as (
            select * from unnest(%(k)s::text[], %(s)s::int[], %(b)s::bytea[]) as t(key, status, body)
        ), up as (
            insert into {_schema()}.kpi_results (key, status, body)
            select key, status, body from new
            on conflict (key) do update set status = excluded.status, body = excluded.body, saved_at = now()
        )
        delete from {_schema()}.kpi_results where not (key = any(%(k)s::text[]))
    """, {"k": keys, "s": [st for _, st, _ in items], "b": [gzip.compress(b, 6) for _, _, b in items]})


def load_results():
    """[(key, status, json_bytes, saved_at)] as last saved."""
    _ensure()
    rows = db.execute(f"select key, status, body, saved_at from {_schema()}.kpi_results")
    return [(r["key"], r["status"], gzip.decompress(r["body"]), r["saved_at"]) for r in rows]


def result_key(path, q):
    return json.dumps([path, [list(p) for p in q]], separators=(",", ":"))


def parse_result_key(s):
    path, q = json.loads(s)
    return path, tuple(tuple(p) for p in q)


# ------------------------------------------------------------------ raw table snapshots
def save_raw(key, entry):
    """Store one history table (the delta_query entry). The pickle is compressed as it is
    written, so only the compressed bytes are ever held in memory."""
    _ensure()
    t = time.time()
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=6) as gz:
        pickle.dump({"df": entry["df"], "dates": entry["dates"]}, gz, protocol=pickle.HIGHEST_PROTOCOL)
    blob = buf.getvalue()
    del buf
    meta = {"format": FORMAT, "cutoff": str(entry["cutoff"]), "full_at": entry["full_at"],
            "sql": hashlib.sha256(entry["sql"].encode()).hexdigest(), "start": str(entry["start"]),
            "rows": len(entry["df"])}
    db.execute(f"""
        insert into {_schema()}.raw_snapshots (key, meta, blob, sig) values (%(k)s, %(m)s, %(b)s, %(g)s)
        on conflict (key) do update set meta = excluded.meta, blob = excluded.blob, sig = excluded.sig,
                                         saved_at = now()
    """, {"k": key, "m": json.dumps(meta), "b": blob, "g": _sign(blob)})
    print(f"{key}: snapshot saved ({meta['rows']} rows, {len(blob) / 1e6:.1f} MB) in {time.time() - t:.1f}s")


def load_raw(key, sql):
    """The delta_query entry saved for `key`, or None if there is none or it does not match
    the current query, format or signing key."""
    import pandas as pd
    _ensure()
    t = time.time()
    rows = db.execute(f"select meta, blob, sig, saved_at from {_schema()}.raw_snapshots where key = %(k)s", {"k": key})
    if not rows:
        return None
    r = rows[0]
    meta, blob = r["meta"], bytes(r["blob"])
    if meta.get("format") != FORMAT or meta.get("sql") != hashlib.sha256(sql.encode()).hexdigest():
        return None  # saved by an older version of the query: read in full
    if not hmac.compare_digest(r["sig"], _sign(blob)):
        print(f"{key}: snapshot signature does not match; ignoring it")
        return None
    with gzip.GzipFile(fileobj=io.BytesIO(blob), mode="rb") as gz:
        data = pickle.load(gz)  # signed by this app (checked above)
    del blob
    print(f"{key}: continuing from snapshot ({meta['rows']} rows, saved {r['saved_at']:%Y-%m-%d %H:%M}) "
          f"in {time.time() - t:.1f}s")
    return {"df": data["df"], "dates": data["dates"], "cutoff": pd.Timestamp(meta["cutoff"]),
            "full_at": float(meta["full_at"]), "sql": sql, "start": pd.Timestamp(meta["start"]),
            "saved_at": r["saved_at"].timestamp()}
