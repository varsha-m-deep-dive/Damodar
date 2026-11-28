"""Auth, delta refresh and Sheets flattening (no database or Google access needed)."""
import pandas as pd
import pytest

from app import auth, config, db, sheets_export


def test_password_hash_roundtrip():
    h = auth.hash_password("correct horse")
    assert auth.verify_password("correct horse", h)
    assert not auth.verify_password("wrong", h)


def test_token_tied_to_password(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "LOCAL_FILE", tmp_path / "users.json")
    monkeypatch.setattr(auth, "_store", None)
    monkeypatch.setattr(config, "ADMIN_EMAIL", None)
    monkeypatch.setattr(config, "PG", {**config.PG, "host": None})
    auth.create_user("a@b.co", "A", "admin", password="password1")
    tok = auth.login("a@b.co", "password1")["token"]
    assert auth.user_from_token(tok)["email"] == "a@b.co"
    assert auth.user_from_token(tok + "x") is None
    auth.change_password("a@b.co", "password1", "password2")
    assert auth.user_from_token(tok) is None          # old sessions signed out
    with pytest.raises(auth.AuthError):
        auth.login("a@b.co", "password1")


def test_reset_link_single_use(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "LOCAL_FILE", tmp_path / "users.json")
    monkeypatch.setattr(auth, "_store", None)
    monkeypatch.setattr(config, "ADMIN_EMAIL", None)
    monkeypatch.setattr(config, "PG", {**config.PG, "host": None})
    link = auth.create_user("v@b.co", "V", "viewer", send_invite=False)["link"]
    token = link.split("token=")[1]
    auth.reset_password("v@b.co", token, "newpassword")
    with pytest.raises(auth.AuthError):
        auth.reset_password("v@b.co", token, "another1pw")


def test_delta_merge(monkeypatch):
    calls = []

    def fake(sql, params):
        calls.append(params["start"])
        days = pd.date_range(params["start"], pd.Timestamp.today().normalize())
        return pd.DataFrame({"date": [d.date() for d in days], "v": len(calls)})

    monkeypatch.setattr(db, "query_df", fake)
    db._raw.pop("t", None)
    start = (pd.Timestamp.today() - pd.Timedelta(days=400)).date()
    a = db.delta_query("t", "SQL", {"start": start}, "date")
    b = db.delta_query("t", "SQL", {"start": start}, "date")
    assert len(a) == len(b) and not b.date.duplicated().any()
    assert pd.Timestamp(calls[1]) > pd.Timestamp(calls[0])        # second call is partial
    assert (b.v.head(10) == 1).all() and (b.v.tail(10) == 2).all()
    assert db.refresh_log["t"]["mode"] == "delta"


def test_flatten():
    pairs, tables = sheets_export.flatten({"total": 5, "kpi": {"a": 1}, "rows": [{"x": 1}, {"x": 2, "y": [1]}]})
    assert ("total", 5) in pairs and ("kpi.a", 1) in pairs
    name, cols, rows = tables[0]
    assert name == "rows" and cols == ["x", "y"] and rows[1] == [2, "[1]"]


def _local_users(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "LOCAL_FILE", tmp_path / "users.json")
    monkeypatch.setattr(auth, "_store", None)
    monkeypatch.setattr(config, "ADMIN_EMAIL", None)
    monkeypatch.setattr(config, "PG", {**config.PG, "host": None})


def test_only_the_user_removes_themselves(tmp_path, monkeypatch):
    _local_users(tmp_path, monkeypatch)
    auth.create_user("a@b.co", "A", "admin", password="password1")
    auth.create_user("b@b.co", "B", "admin", password="password2")
    auth.create_user("v@b.co", "V", "viewer", password="password3")
    for change in ({"active": False}, {"role": "viewer"}):          # nobody takes away someone else's access
        with pytest.raises(auth.AuthError):
            auth.update_user("b@b.co", "a@b.co", **change)
    with pytest.raises(auth.AuthError):
        auth.update_user("a@b.co", "a@b.co", active=False)          # not even their own, through the admin list
    auth.update_user("v@b.co", "a@b.co", role="admin")              # adding access is allowed
    with pytest.raises(auth.AuthError):
        auth.remove_self("b@b.co", "wrong-password")
    auth.remove_self("b@b.co", "password2")
    assert not auth.store().get("b@b.co")["active"]                 # disabled, not deleted
    with pytest.raises(auth.AuthError):
        auth.login("b@b.co", "password2")
    auth.update_user("b@b.co", "a@b.co", active=True)               # an admin can enable them again
    auth.remove_self("v@b.co", "password3")
    auth.remove_self("b@b.co", "password2")
    with pytest.raises(auth.AuthError):
        auth.remove_self("a@b.co", "password1")                     # the last admin stays


def test_database_store_keeps_accounts(monkeypatch):
    """DbStore against a stand-in for db.execute that keeps rows in a dict."""
    import re as _re
    table, statements = {}, []

    def fake_execute(sql, params=None):
        statements.append(sql)
        s = " ".join(sql.split()).lower()
        if s.startswith("select"):
            return [dict(r) for r in table.values()]
        if s.startswith("insert"):
            assert "on conflict (email) do update" in s
            table[params["email"]] = dict(params)
        return []

    monkeypatch.setattr(auth.db, "execute", fake_execute)
    monkeypatch.setattr(config, "AUTH_SCHEMA", "dashboard")
    monkeypatch.setattr(config, "PG", {**config.PG, "host": "db.example"})
    monkeypatch.setattr(config, "DEMO_EXCEL", None)
    monkeypatch.setattr(config, "ADMIN_EMAIL", "boss@b.co")
    monkeypatch.setattr(config, "ADMIN_PASSWORD", "password1")
    monkeypatch.setattr(auth, "_store", None)
    assert auth.store().name == "database"
    ddl = " ".join(statements[0].split()).lower()
    assert "create table if not exists dashboard.users" in ddl
    assert "before delete on dashboard.users" in ddl and "before truncate on dashboard.users" in ddl
    assert table["boss@b.co"]["role"] == "admin" and table["boss@b.co"]["active"] is True
    auth.create_user("v@b.co", "V", "viewer", password="password2")
    auth.login("v@b.co", "password2")
    assert table["v@b.co"]["last_login"]                      # sign-in is recorded, nobody is lost
    assert set(table) == {"boss@b.co", "v@b.co"}
    monkeypatch.setattr(auth, "_store", None)                   # a restart reads the table again
    assert set(auth.store().all()) == {"boss@b.co", "v@b.co"}
    assert not any(_re.match(r"\s*delete", s, _re.I) for s in statements)
    with pytest.raises(RuntimeError):
        monkeypatch.setattr(config, "AUTH_SCHEMA", "bad; drop")
        auth.DbStore()
