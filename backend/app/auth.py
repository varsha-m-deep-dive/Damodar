"""Login accounts, sessions and password reset.

Accounts live in a private Google Sheet (USERS_SHEET_ID, tab "users"). Without it (local
development) they live in backend/data/users.local.json. Passwords are stored only as scrypt
hashes. A login returns a signed token (HMAC-SHA256 with AUTH_SECRET) that the dashboard sends
as `Authorization: Bearer <token>`. Tokens carry a fingerprint of the password hash, so
changing or resetting a password signs out every other session of that user."""
import base64
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config, emailer, gsheets

COLUMNS = ["email", "name", "role", "password_hash", "active", "created_at", "last_login",
           "reset_hash", "reset_expires"]
ROLES = ("admin", "viewer")
MIN_PASSWORD_LEN = 8
INVITE_DAYS = 7
LOCAL_FILE = Path(__file__).resolve().parents[1] / "data" / "users.local.json"
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class AuthError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _now():
    return datetime.now(timezone.utc)


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(s):
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def norm_email(e):
    return (e or "").strip().lower()


# ------------------------------------------------------------------ passwords
def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    n, r, p = 2 ** 14, 8, 1
    h = hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, dklen=32)
    return f"scrypt${n}${r}${p}${base64.b64encode(salt).decode()}${base64.b64encode(h).decode()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, h = stored.split("$")
        if algo != "scrypt":
            return False
        calc = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r),
                              p=int(p), dklen=32)
        return hmac.compare_digest(calc, base64.b64decode(h))
    except Exception:
        return False


def check_password_rules(password):
    if not password or len(password) < MIN_PASSWORD_LEN:
        raise AuthError(f"Password must be at least {MIN_PASSWORD_LEN} characters.")
    if len(password) > 200:
        raise AuthError("Password is too long.")


def _sha(s):
    return hashlib.sha256(s.encode()).hexdigest()


# ------------------------------------------------------------------ tokens
_secret = None


def _key():
    global _secret
    if _secret is None:
        if config.AUTH_SECRET:
            _secret = config.AUTH_SECRET.encode()
        else:
            print("WARNING: AUTH_SECRET is not set; using a random key (everyone is signed out on restart).")
            _secret = secrets.token_bytes(32)
    return _secret


def _b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _pv(user):
    """Password fingerprint: changes whenever the password changes."""
    return _sha(user.get("password_hash") or "")[:12]


def make_token(user) -> str:
    payload = {"sub": user["email"], "role": user["role"], "pv": _pv(user),
               "exp": int(time.time() + config.SESSION_HOURS * 3600)}
    body = _b64(json.dumps(payload, separators=(",", ":")).encode())
    sig = _b64(hmac.new(_key(), body.encode(), hashlib.sha256).digest())
    return f"{body}.{sig}"


def user_from_token(token: str):
    """Return the public user dict for a valid token, else None."""
    try:
        body, sig = token.split(".")
        good = _b64(hmac.new(_key(), body.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, good):
            return None
        payload = json.loads(_unb64(body))
        if payload.get("exp", 0) < time.time():
            return None
        user = store().get(payload.get("sub"))
        if not user or not user["active"] or _pv(user) != payload.get("pv"):
            return None
        return public(user)
    except Exception:
        return None


def public(user):
    return {"email": user["email"], "name": user.get("name") or "", "role": user["role"],
            "active": user["active"], "created_at": user.get("created_at") or "",
            "last_login": user.get("last_login") or "",
            "has_password": bool(user.get("password_hash"))}


# ------------------------------------------------------------------ user stores
def _row_to_user(r):
    u = {c: ("" if r.get(c) is None else str(r.get(c))) for c in COLUMNS}
    u["email"] = norm_email(u["email"])
    u["role"] = u["role"] if u["role"] in ROLES else "viewer"
    u["active"] = u["active"].strip().upper() not in ("FALSE", "0", "NO", "N")
    return u


def _user_to_row(u):
    return [("TRUE" if u.get(c) else "FALSE") if c == "active" else str(u.get(c) or "") for c in COLUMNS]


class _Store:
    """Common cache + lock. Subclasses implement _read() -> {email: user} and
    _write_all({email: user}).

    Every API request checks its token against this list, so reads never wait on the store
    once it has been loaded: a list older than TTL is served as is while a background thread
    re-reads it (stale-while-revalidate). Loads and saves never overlap (_io_lock), so a
    background read cannot overwrite a change saved through this server.

    A save re-reads the store, changes the one user and writes the whole list back, so it
    never depends on a row number remembered from an earlier read (rows may have moved)."""
    TTL = 30

    def __init__(self):
        self._lock = threading.RLock()      # guards _users / _at
        self._io_lock = threading.RLock()   # one load or save at a time
        self._users = None
        self._at = 0
        self._refreshing = False

    def _reload(self):
        with self._io_lock:
            users = self._read()
            with self._lock:
                self._users, self._at = users, time.time()

    def _refresh_in_background(self):
        with self._lock:
            if self._refreshing:
                return
            self._refreshing = True

        def run():
            try:
                self._reload()
            except Exception as e:  # keep serving the last good list
                print(f"WARNING: user list refresh failed: {e}")
                with self._lock:
                    self._at = time.time()  # do not retry on every request
            finally:
                with self._lock:
                    self._refreshing = False

        threading.Thread(target=run, name="user-store-refresh", daemon=True).start()

    def all(self):
        with self._lock:
            users, age = self._users, time.time() - self._at
        if users is None or self.TTL <= 0:
            self._reload()  # first use (or a cheap local store): read now
        elif age > self.TTL:
            self._refresh_in_background()
        with self._lock:
            return dict(self._users)

    def get(self, email):
        return self.all().get(norm_email(email))

    def save(self, user):
        with self._io_lock:
            users = self._read()
            users[user["email"]] = user
            self._write_all(users)
            with self._lock:
                self._users, self._at = users, time.time()


def _ordered_rows(users):
    """Sheet rows for the users, oldest account first."""
    us = sorted(users.values(), key=lambda u: (u.get("created_at") or "", u["email"]))
    return [_user_to_row(u) for u in us]


def _pad(row):
    return (list(row) + [""] * len(COLUMNS))[:len(COLUMNS)]


class SheetStore(_Store):
    """Accounts in the "users" tab, plus a hidden copy in "users_backup" that only this app
    writes. Both tabs are protected so only the service account (and the spreadsheet owner)
    can edit them.

    Accounts are never deleted. When the sheet is read, the backup is the record: a user
    deleted from the "users" tab, or whose role / status / password was changed there by
    hand, is put back as the app last saved them. Rows added by hand to "users" are kept.
    A user who is in memory but missing from both tabs (both wiped while the server runs)
    is put back too."""
    name = "google-sheet"
    TAB, BACKUP = "users", "users_backup"

    def _spreadsheet(self):
        sh = getattr(self, "_sh", None)
        if sh is None:
            sh = gsheets.open_sheet(config.USERS_SHEET_ID, "users")
            self._setup(sh)
            self._sh = sh
        return sh

    def _setup(self, sh):
        """Create the tabs if missing, hide the backup and protect both (once)."""
        titles = {ws.title for ws in sh.worksheets()}
        for t in (self.TAB, self.BACKUP):
            if t not in titles:
                sh.add_worksheet(t, rows=500, cols=len(COLUMNS))
        meta = sh.fetch_sheet_metadata(
            params={"fields": "sheets(properties(sheetId,title,hidden),protectedRanges(protectedRangeId,range))"})
        sa = gsheets.service_account_email()
        reqs = []
        for s in meta.get("sheets", []):
            p = s["properties"]
            if p["title"] not in (self.TAB, self.BACKUP):
                continue
            if p["title"] == self.BACKUP and not p.get("hidden"):
                reqs.append({"updateSheetProperties": {"properties": {"sheetId": p["sheetId"], "hidden": True},
                                                       "fields": "hidden"}})
            whole_tab = any(set(r.get("range", {})) <= {"sheetId"} for r in s.get("protectedRanges", []))
            if sa and not whole_tab:
                reqs.append({"addProtectedRange": {"protectedRange": {
                    "range": {"sheetId": p["sheetId"]},
                    "description": "Dashboard accounts: change them on the dashboard's Users page.",
                    "editors": {"users": [sa]}}}})
        if reqs:
            try:
                sh.batch_update({"requests": reqs})
            except Exception as e:  # the store still works unprotected
                print(f"WARNING: could not hide/protect the users tabs: {e}")

    def _get_values(self):
        def get():
            res = self._spreadsheet().values_batch_get([f"'{self.TAB}'", f"'{self.BACKUP}'"])
            return [vr.get("values", []) for vr in res.get("valueRanges", [])]
        try:
            return get()
        except Exception:  # handle went stale (or a tab was deleted): open the sheet again
            self._sh = None
            return get()

    @staticmethod
    def _users_in(values):
        out = {}
        for row in values[1:]:
            u = _row_to_user(dict(zip(COLUMNS, _pad(row))))
            if u["email"]:
                out[u["email"]] = u
        return out

    def _read(self):
        main_v, backup_v = self._get_values()
        main, backup = self._users_in(main_v), self._users_in(backup_v)
        with self._lock:
            mem = dict(self._users or {})
        users = {**mem, **backup}               # the backup is the record; memory fills gaps
        for e, u in main.items():
            if e not in users:
                users[e] = u                   # added by hand to the sheet
            elif u.get("name") and u["name"] != users[e].get("name"):
                users[e] = dict(users[e], name=u["name"])  # a name can be corrected in the sheet
        want = [COLUMNS] + _ordered_rows(users)
        if [_pad(r) for r in main_v] != want or [_pad(r) for r in backup_v] != want:
            lost = sorted(set(users) - set(main))
            if lost:
                print(f"users sheet: restoring {', '.join(lost)}")
            try:
                self._write_all(users, sizes=(len(main_v), len(backup_v)))
            except Exception as e:
                print(f"WARNING: could not repair the users sheet: {e}")
        return users

    def _write_all(self, users, sizes=None):
        rows = [COLUMNS] + _ordered_rows(users)
        sh = self._spreadsheet()
        sh.values_batch_update(body={"valueInputOption": "RAW", "data": [
            {"range": f"'{t}'!A1", "values": rows} for t in (self.TAB, self.BACKUP)]})
        # clear rows below the list (left over, or added by hand between our read and write)
        tails = [f"'{t}'!A{len(rows) + 1}:Z" for t, n in zip((self.TAB, self.BACKUP), sizes or (None, None))
                 if n is None or n > len(rows)]
        if tails:
            sh.values_batch_clear(body={"ranges": tails})


class FileStore(_Store):
    name = "local-file"
    TTL = 0

    def _read(self):
        if not LOCAL_FILE.exists():
            return {}
        rows = json.loads(LOCAL_FILE.read_text(encoding="utf-8"))
        return {u["email"]: u for u in map(_row_to_user, rows) if u["email"]}

    def _write_all(self, users):
        rows = [dict(zip(COLUMNS, r)) for r in _ordered_rows(users)]
        LOCAL_FILE.parent.mkdir(parents=True, exist_ok=True)
        LOCAL_FILE.write_text(json.dumps(rows, indent=1), encoding="utf-8")


_store = None
_store_lock = threading.Lock()


def store() -> _Store:
    global _store
    with _store_lock:
        if _store is None:
            _store = SheetStore() if config.USERS_SHEET_ID else FileStore()
            _bootstrap(_store)
        return _store


def _bootstrap(s):
    """Create the first admin from ADMIN_EMAIL / ADMIN_PASSWORD when there is no admin yet."""
    email = norm_email(config.ADMIN_EMAIL)
    if not email:
        return
    users = s.all()
    if any(u["role"] == "admin" for u in users.values()):
        return
    u = users.get(email) or _new_user(email, "Admin", "admin")
    u["role"], u["active"] = "admin", True
    if config.ADMIN_PASSWORD and not u.get("password_hash"):
        u["password_hash"] = hash_password(config.ADMIN_PASSWORD)
    s.save(u)
    print(f"Created admin account {email}")


def _new_user(email, name, role):
    return {"email": email, "name": name or "", "role": role, "password_hash": "", "active": True,
            "created_at": _iso(_now()), "last_login": "", "reset_hash": "", "reset_expires": ""}


# ------------------------------------------------------------------ login rate limit
_fails = {}
_fails_lock = threading.Lock()
MAX_FAILS, FAIL_WINDOW = 8, 15 * 60


def _too_many(*keys):
    now = time.time()
    with _fails_lock:
        for k in keys:
            _fails[k] = [t for t in _fails.get(k, []) if now - t < FAIL_WINDOW]
            if len(_fails[k]) >= MAX_FAILS:
                return True
    return False


def _record_fail(*keys):
    with _fails_lock:
        for k in keys:
            _fails.setdefault(k, []).append(time.time())


# ------------------------------------------------------------------ actions
def login(email, password, ip="?"):
    email = norm_email(email)
    if _too_many(f"e:{email}", f"ip:{ip}"):
        raise AuthError("Too many failed attempts. Try again in 15 minutes.", 429)
    u = store().get(email)
    if not u or not u["active"] or not u.get("password_hash") or not verify_password(password or "", u["password_hash"]):
        _record_fail(f"e:{email}", f"ip:{ip}")
        raise AuthError("Wrong email or password.", 401)
    u = dict(u, last_login=_iso(_now()))
    try:
        store().save(u)
    except Exception as e:  # never block a login on a bookkeeping write
        print(f"could not record last_login: {e}")
    return {"token": make_token(u), "user": public(u), "expires_in_hours": config.SESSION_HOURS}


def change_password(email, current, new):
    u = store().get(email)
    if not u or not verify_password(current or "", u.get("password_hash") or ""):
        raise AuthError("Current password is wrong.", 401)
    check_password_rules(new)
    u = dict(u, password_hash=hash_password(new), reset_hash="", reset_expires="")
    store().save(u)
    return {"token": make_token(u), "user": public(u)}


def _issue_reset(u, minutes, base_url=None):
    token = secrets.token_urlsafe(32)
    u = dict(u, reset_hash=_sha(token), reset_expires=_iso(_now() + timedelta(minutes=minutes)))
    store().save(u)
    from urllib.parse import urlencode
    base = (config.FRONTEND_URL or base_url or "http://localhost:5173").rstrip("/")
    link = f"{base}/#reset?{urlencode({'email': u['email'], 'token': token})}"
    return u, link


def forgot_password(email, base_url=None):
    """Always answers the same way, so it cannot be used to find out which emails exist."""
    u = store().get(email)
    if u and u["active"]:
        u, link = _issue_reset(u, config.RESET_TOKEN_MINUTES, base_url)
        try:
            emailer.send_reset(u["email"], u.get("name"), link, config.RESET_TOKEN_MINUTES, invite=False)
        except Exception as e:
            print(f"reset email to {u['email']} failed: {e}")
    return {"ok": True, "message": "If that email has an account, a reset link has been sent."}


def reset_password(email, token, new):
    u = store().get(email)
    exp = _parse_iso(u.get("reset_expires")) if u else None
    if (not u or not u["active"] or not u.get("reset_hash") or not exp or exp < _now()
            or not hmac.compare_digest(u["reset_hash"], _sha(token or ""))):
        raise AuthError("This reset link is invalid or has expired. Ask for a new one.", 400)
    check_password_rules(new)
    u = dict(u, password_hash=hash_password(new), reset_hash="", reset_expires="")
    store().save(u)
    return {"token": make_token(u), "user": public(u)}


# ------------------------------------------------------------------ admin
def list_users():
    return {"users": sorted((public(u) for u in store().all().values()), key=lambda u: u["email"]),
            "store": store().name, "email_enabled": emailer.enabled()}


def create_user(email, name, role, password=None, send_invite=True, base_url=None):
    email = norm_email(email)
    if not EMAIL_RE.match(email):
        raise AuthError("Enter a valid email address.")
    if role not in ROLES:
        raise AuthError(f"Role must be one of {', '.join(ROLES)}.")
    if store().get(email):
        raise AuthError("A user with that email already exists.", 409)
    u = _new_user(email, name, role)
    if password:
        check_password_rules(password)
        u["password_hash"] = hash_password(password)
    store().save(u)
    out = {"user": public(u)}
    if not password:
        u, link = _issue_reset(u, INVITE_DAYS * 24 * 60, base_url)
        out["link"] = link
        out["emailed"] = False
        if send_invite and emailer.enabled():
            try:
                emailer.send_reset(email, name, link, INVITE_DAYS * 24 * 60, invite=True)
                out["emailed"] = True
            except Exception as e:
                out["email_error"] = str(e)
    return out


def update_user(email, actor_email, name=None, role=None, active=None):
    """Admins can rename anyone, make a viewer an admin and re-enable a disabled account.
    Taking access away (disabling, or admin -> viewer) is left to the person themselves:
    see remove_self."""
    u = store().get(email)
    if not u:
        raise AuthError("No such user.", 404)
    old, u = u, dict(u)
    if name is not None:
        u["name"] = name
    if role is not None:
        if role not in ROLES:
            raise AuthError("Unknown role.")
        u["role"] = role
    if active is not None:
        u["active"] = bool(active)
    if (old["role"] == "admin" and u["role"] != "admin") or (old["active"] and not u["active"]):
        if norm_email(email) == norm_email(actor_email):
            raise AuthError("To remove your own access, use “Remove my account” on the Account page.", 403)
        raise AuthError(f"Only {old['email']} can remove their own access.", 403)
    store().save(u)
    return {"user": public(u)}


def _active_admins():
    return [u for u in store().all().values() if u["role"] == "admin" and u["active"]]


def remove_self(email, password):
    """The signed-in user disables their own account (the row stays in the sheet, so an
    admin can enable it again). The password is asked again so a borrowed screen cannot do it."""
    u = store().get(email)
    if not u or not u["active"]:
        raise AuthError("No such user.", 404)
    if not verify_password(password or "", u.get("password_hash") or ""):
        raise AuthError("Password is wrong.", 401)
    if u["role"] == "admin" and len(_active_admins()) <= 1:
        raise AuthError("You are the only admin. Make someone else an admin first, so the dashboard keeps one.")
    u = dict(u, active=False)
    store().save(u)
    return {"ok": True, "user": public(u)}


def admin_reset_link(email, send_email=False, base_url=None):
    u = store().get(email)
    if not u:
        raise AuthError("No such user.", 404)
    minutes = 24 * 60
    u, link = _issue_reset(u, minutes, base_url)
    out = {"link": link, "expires_hours": 24, "emailed": False}
    if send_email and emailer.enabled():
        try:
            emailer.send_reset(u["email"], u.get("name"), link, minutes, invite=not u.get("password_hash"))
            out["emailed"] = True
        except Exception as e:
            out["email_error"] = str(e)
    return out
