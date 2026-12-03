"""FastAPI entry point.

    cd backend
    uvicorn app.main:app --reload --port 8000

Serves /api/* and, if the React app has been built (frontend/dist), the dashboard itself.
Every /api route except health and the sign-in/reset routes needs `Authorization: Bearer <token>`."""
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from . import auth, config, engine, gsheets, sheets_export
from .api import ROUTES, UNCACHED, cached_result, respond

if config.ROLE not in ("all", "web", "engine"):
    raise RuntimeError(f"ROLE must be all, web or engine, not {config.ROLE!r}")
if config.ROLE in ("web", "engine") and not config.INTERNAL_TOKEN:
    raise RuntimeError("ROLE=web/engine needs AUTH_SECRET (it signs the calls between them).")
if config.ROLE == "web" and not config.ENGINE_URL:
    raise RuntimeError("ROLE=web needs ENGINE_URL (the engine's private address).")

app = FastAPI(title="Damodara Oil Mill – KPI dashboard API", version="1.1")

PUBLIC = {"/api/health", "/api/auth/login", "/api/auth/forgot", "/api/auth/reset", "/api/auth/config"}
ADMIN_PREFIXES = ("/api/admin/",)
SYSTEM_USER = {"email": "web", "name": "Web", "role": "admin"}  # engine: call made by the web role itself


@app.middleware("http")
async def require_login(request: Request, call_next):
    path = request.url.path
    if config.ROLE == "engine":
        # Only the web role talks to the engine. The health check path stays open.
        if path == "/api/auth/config":
            return await call_next(request)
        import hmac
        if not hmac.compare_digest(request.headers.get("x-internal-token", ""), config.INTERNAL_TOKEN):
            return JSONResponse({"error": "Not found."}, status_code=404)
        import json
        try:
            request.state.user = json.loads(request.headers.get("x-dashboard-user") or "null") or SYSTEM_USER
        except ValueError:
            request.state.user = SYSTEM_USER
        return await call_next(request)
    if request.method == "OPTIONS" or not path.startswith("/api/") or path in PUBLIC:
        return await call_next(request)
    if not config.AUTH_REQUIRED:
        request.state.user = {"email": "local", "name": "Local", "role": "admin"}
        return await call_next(request)
    header = request.headers.get("authorization", "")
    token = header[7:] if header.lower().startswith("bearer ") else ""
    user = await run_in_threadpool(auth.user_from_token, token) if token else None
    if not user:
        return JSONResponse({"error": "Please sign in.", "auth": True}, status_code=401)
    if path.startswith(ADMIN_PREFIXES) and user["role"] != "admin":
        return JSONResponse({"error": "Admins only."}, status_code=403)
    request.state.user = user
    return await call_next(request)


# Added after the auth middleware so it wraps it: 401s still carry CORS headers.
# KPI tables can be a few hundred KB of JSON; compressed they are ~10x smaller.
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=5)
app.add_middleware(CORSMiddleware, allow_origins=config.ALLOWED_ORIGINS, allow_methods=["GET", "POST"],
                   allow_headers=["Authorization", "Content-Type"], max_age=600)


async def _body(request: Request) -> dict:
    try:
        b = await request.json()
        return b if isinstance(b, dict) else {}
    except Exception:
        return {}


def _own_url(request: Request) -> str:
    """This server's public address (DigitalOcean passes the original scheme in x-forwarded-proto)."""
    proto = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip()
    return f"{proto}://{request.headers.get('host', request.url.netloc)}"


def _admin_base(request: Request) -> str:
    """Where the signed-in admin is using the dashboard (e.g. the Vercel site), for links they copy."""
    origin = request.headers.get("origin", "").rstrip("/")
    return origin if origin.startswith(("https://", "http://")) else _own_url(request)


async def _run(fn, *args, **kw):
    try:
        return JSONResponse(await run_in_threadpool(fn, *args, **kw))
    except auth.AuthError as e:
        return JSONResponse({"error": str(e)}, status_code=e.status)
    except gsheets.SheetsNotConfigured as e:
        return JSONResponse({"error": str(e)}, status_code=503)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JSONResponse({"error": f"{type(e).__name__}: {e}"}, status_code=500)


# ------------------------------------------------------------------ auth
@app.get("/api/auth/config")
async def auth_config():
    from . import emailer
    from . import db
    return {"auth_required": config.AUTH_REQUIRED, "email_enabled": emailer.enabled(), "data_loading": db.warm_status,
            "role": config.ROLE}


@app.post("/api/auth/login")
async def login(request: Request):
    b = await _body(request)
    ip = request.headers.get("x-forwarded-for", request.client.host if request.client else "?").split(",")[0]
    return await _run(auth.login, b.get("email"), b.get("password"), ip)


@app.post("/api/auth/forgot")
async def forgot(request: Request):
    b = await _body(request)
    # never trust the Origin header here: anyone can call this, and the link carries a reset token
    return await _run(auth.forgot_password, b.get("email"), base_url=_own_url(request))


@app.post("/api/auth/reset")
async def reset(request: Request):
    b = await _body(request)
    return await _run(auth.reset_password, b.get("email"), b.get("token"), b.get("password"))


@app.get("/api/auth/me")
async def me(request: Request):
    return {"user": request.state.user}


@app.post("/api/auth/change-password")
async def change_password(request: Request):
    b = await _body(request)
    return await _run(auth.change_password, request.state.user["email"], b.get("current"), b.get("password"))


@app.post("/api/auth/remove-me")
async def remove_me(request: Request):
    b = await _body(request)
    return await _run(auth.remove_self, request.state.user["email"], b.get("password"))


# ------------------------------------------------------------------ admin: users
@app.get("/api/admin/users")
async def users(request: Request):
    return await _run(auth.list_users)


@app.post("/api/admin/users")
async def create_user(request: Request):
    b = await _body(request)
    return await _run(auth.create_user, b.get("email"), b.get("name"), b.get("role", "viewer"),
                      b.get("password") or None, bool(b.get("send_invite", True)), base_url=_admin_base(request))


@app.post("/api/admin/users/update")
async def update_user(request: Request):
    b = await _body(request)
    return await _run(auth.update_user, b.get("email"), request.state.user["email"], b.get("name"),
                      b.get("role"), b.get("active"))


@app.post("/api/admin/users/reset-link")
async def reset_link(request: Request):
    b = await _body(request)
    return await _run(auth.admin_reset_link, b.get("email"), bool(b.get("send_email")), base_url=_admin_base(request))


# ------------------------------------------------------------------ admin: Google Sheets export
async def _to_engine(request: Request, remember=False):
    """Web role: pass this request to the engine and return its answer."""
    body = await request.body() if request.method == "POST" else None
    code, data, ctype = await run_in_threadpool(engine.forward, request.method, request.url.path,
                                                request.url.query, body, request.state.user, remember)
    return Response(data, status_code=code, media_type=ctype.split(";")[0])


@app.get("/api/admin/sheets/status")
async def sheets_status(request: Request):
    if config.ROLE == "web":
        return await _to_engine(request, remember=True)
    return {**sheets_export.status, "configured": bool(config.KPI_SHEET_ID and gsheets.configured()),
            "service_account": gsheets.service_account_email(),
            "interval_minutes": config.SHEETS_EXPORT_INTERVAL_MINUTES,
            "url": f"https://docs.google.com/spreadsheets/d/{config.KPI_SHEET_ID}" if config.KPI_SHEET_ID else None}


@app.post("/api/admin/sheets/export")
async def sheets_run(request: Request):
    if config.ROLE == "web":
        return await _to_engine(request)
    return await _run(sheets_export.run_export)


# ------------------------------------------------------------------ KPI routes
@app.get("/api/internal/results")
async def internal_results(request: Request):
    """Engine: finished figures changed since ?since= (read by the web role's sync)."""
    if config.ROLE == "web":
        return JSONResponse({"error": "Not found."}, status_code=404)
    from .api import changes
    try:
        since = float(request.query_params.get("since", 0))
    except ValueError:
        since = 0.0
    import json
    body = await run_in_threadpool(lambda: json.dumps(changes(since), separators=(",", ":"), default=str).encode())
    return Response(body, media_type="application/json")


@app.get("/api/internal/engine")
async def engine_status(request: Request):
    """Web: is the link to the engine working (signed-in users only)."""
    return {"role": config.ROLE, **engine.status}


def _make(path):
    async def endpoint(request: Request):
        if config.ROLE == "web":
            hit = None if path in UNCACHED else cached_result(path, request.query_params)
            if hit:
                return Response(hit[1], status_code=hit[0], media_type="application/json")
            # meta / status calls, refresh, or a view not computed yet: the engine answers
            return await _to_engine(request, remember=path in ("/api/meta", "/api/refresh/status", "/api/health"))
        status, body = await run_in_threadpool(respond, path, request.query_params)
        return Response(body, status_code=status, media_type="application/json")
    endpoint.__name__ = path.strip("/").replace("/", "_").replace("-", "_")
    return endpoint


for _p in ROUTES:
    app.add_api_route(_p, _make(_p), methods=["GET"])


@app.on_event("startup")
async def _startup():
    from .api import restore_results
    print(f"starting as ROLE={config.ROLE}")
    if config.ROLE == "web":
        if config.AUTH_REQUIRED:
            try:
                await run_in_threadpool(auth.store)
            except Exception as e:
                print(f"WARNING: user store not ready: {e}")
        await run_in_threadpool(restore_results)  # last saved figures (Spaces) until the engine answers
        engine.start_sync()
        return
    if config.AUTH_REQUIRED and config.ROLE == "all":
        try:
            await run_in_threadpool(auth.store)  # creates the first admin if needed
        except Exception as e:
            print(f"WARNING: user store not ready: {e}")
    sheets_export.start_scheduler()
    from . import db, loaders
    from .api import precompute
    await run_in_threadpool(restore_results)  # pages open at once with the last saved figures
    db.start_warmer(loaders.ALL, before=loaders.prefetch_raw, after=precompute)


_dist = Path(__file__).resolve().parents[2] / "frontend" / "dist"
if _dist.exists() and config.ROLE != "engine":
    app.mount("/", StaticFiles(directory=_dist, html=True), name="dashboard")
