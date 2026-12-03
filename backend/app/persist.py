"""Durable copies of the server's in-memory state, kept outside the server so a restart or
deploy does not start from nothing (the host's disk is replaced at every restart).

Where they are kept:
- DigitalOcean Spaces (objstore.py), when SPACES_BUCKET and its keys are set. Spaces is in the
  same region as the app (Bangalore), so loading them takes seconds. This is the normal setup.
- Otherwise the dashboard's own schema (AUTH_SCHEMA, default "dashboard") of the Postgres
  database. Also read as a fallback when Spaces has nothing yet (first start after switching).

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

import struct

from . import config, db, objstore

FORMAT = 1
_MAGIC = b"DMS1"
_ready = False
_ready_lock = threading.Lock()


def enabled() -> bool:
    return bool(config.PERSIST_STATE and not config.DEMO_EXCEL and (objstore.enabled() or config.PG.get("host")))


def where() -> str:
    return "spaces" if objstore.enabled() else "database"


def _pack(meta: dict, blob: bytes) -> bytes:
    """One Spaces object: magic, signature over (meta + blob), meta length, meta JSON, blob."""
    m = json.dumps(meta, separators=(",", ":")).encode()
    return _MAGIC + _sign(m + blob).encode() + struct.pack(">I", len(m)) + m + blob


def _unpack(data: bytes):
    """(meta, blob), or None if the object is not one of ours or its signature does not match."""
    if not data or data[:4] != _MAGIC:
        return None
    sig, (n,) = data[4:68].decode(), struct.unpack(">I", data[68:72])
    m, blob = data[72:72 + n], data[72 + n:]
    if not hmac.compare_digest(sig, _sign(m + blob)):
        return None
    return json.loads(m), blob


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
    """items: [(key, status, json_bytes)]. Replaces the stored set in one write."""
    if objstore.enabled():
        from datetime import datetime, timezone
        bundle = [[k, st, b.decode()] for k, st, b in items]
        blob = gzip.compress(json.dumps(bundle, separators=(",", ":"), ensure_ascii=False).encode(), 6)
        objstore.put("kpi_results.bin", _pack({"format": FORMAT, "count": len(items),
                                                "saved_at": datetime.now(timezone.utc).isoformat()}, blob))
        return
    _save_results_db(items)


def _save_results_db(items):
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
    if objstore.enabled():
        from datetime import datetime
        got = _unpack(objstore.get("kpi_results.bin"))
        if got:
            meta, blob = got
            at = datetime.fromisoformat(meta["saved_at"])
            return [(k, st, b.encode(), at) for k, st, b in json.loads(gzip.decompress(blob))]
        if not config.PG.get("host"):
            return []
        # nothing in Spaces yet: use what the database copy has (first start after switching)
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
    t = time.time()
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=6) as gz:
        pickle.dump({"df": entry["df"], "dates": entry["dates"]}, gz, protocol=pickle.HIGHEST_PROTOCOL)
    blob = buf.getvalue()
    del buf
    meta = {"format": FORMAT, "cutoff": str(entry["cutoff"]), "full_at": entry["full_at"],
            "sql": hashlib.sha256(entry["sql"].encode()).hexdigest(), "start": str(entry["start"]),
            "rows": len(entry["df"]), "saved": time.time()}
    if objstore.enabled():
        objstore.put(f"raw/{key}.bin", _pack(meta, blob))
        print(f"{key}: snapshot saved to Spaces ({meta['rows']} rows, {len(blob) / 1e6:.1f} MB) "
              f"in {time.time() - t:.1f}s")
        return
    _ensure()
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
    from datetime import datetime, timezone
    t = time.time()
    meta = None
    if objstore.enabled():
        data = objstore.get(f"raw/{key}.bin")
        if data is not None:
            got = _unpack(data)
            del data
            if not got:
                print(f"{key}: Spaces snapshot signature does not match; ignoring it")
                return None
            meta, blob = got
            saved_at = datetime.fromtimestamp(meta.get("saved", 0), timezone.utc)
        elif not config.PG.get("host"):
            return None
    if meta is None:  # database copy (no Spaces, or nothing in Spaces yet)
        _ensure()
        rows = db.execute(f"select meta, blob, sig, saved_at from {_schema()}.raw_snapshots where key = %(k)s",
                          {"k": key})
        if not rows:
            return None
        r = rows[0]
        meta, blob, saved_at = r["meta"], bytes(r["blob"]), r["saved_at"]
        if not hmac.compare_digest(r["sig"], _sign(blob)):
            print(f"{key}: snapshot signature does not match; ignoring it")
            return None
    if meta.get("format") != FORMAT or meta.get("sql") != hashlib.sha256(sql.encode()).hexdigest():
        return None  # saved by an older version of the query: read in full
    with gzip.GzipFile(fileobj=io.BytesIO(blob), mode="rb") as gz:
        data = pickle.load(gz)  # signed by this app (checked above)
    del blob
    print(f"{key}: continuing from {where()} snapshot ({meta['rows']} rows, saved {saved_at:%Y-%m-%d %H:%M}) "
          f"in {time.time() - t:.1f}s")
    return {"df": data["df"], "dates": data["dates"], "cutoff": pd.Timestamp(meta["cutoff"]),
            "full_at": float(meta["full_at"]), "sql": sql, "start": pd.Timestamp(meta["start"]),
            "saved_at": saved_at.timestamp()}
