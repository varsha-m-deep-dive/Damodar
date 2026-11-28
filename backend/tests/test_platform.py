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


class _FakeSpreadsheet:
    """Just enough of gspread's Spreadsheet for SheetStore."""
    def __init__(self):
        self.tabs = {}

    def worksheets(self):
        return [type("W", (), {"title": t})() for t in self.tabs]

    def add_worksheet(self, title, rows, cols):
        self.tabs[title] = []

    def fetch_sheet_metadata(self, params=None):
        return {"sheets": []}

    def values_batch_get(self, ranges):
        return {"valueRanges": [{"values": [list(r) for r in self.tabs[r.strip("'")]]} for r in ranges]}

    def values_batch_update(self, body):
        for d in body["data"]:
            self.tabs[d["range"].split("!")[0].strip("'")] = [list(r) for r in d["values"]]

    def values_batch_clear(self, body):
        pass


def test_sheet_rows_removed_by_hand_come_back(monkeypatch):
    fake = _FakeSpreadsheet()
    monkeypatch.setattr(auth.gsheets, "open_sheet", lambda *a: fake)
    s = auth.SheetStore()
    u = auth._new_user("a@b.co", "A", "admin")
    s.save(u)
    s.save(auth._new_user("v@b.co", "V", "viewer"))
    fake.tabs["users"] = fake.tabs["users"][:1]                      # someone deletes every row
    fake.tabs["users"].append(auth._user_to_row(dict(u, role="viewer", active=False)))  # and tampers with one
    s._reload()
    assert set(s.all()) == {"a@b.co", "v@b.co"}
    assert s.get("a@b.co")["role"] == "admin" and s.get("a@b.co")["active"]
    assert fake.tabs["users"] == fake.tabs["users_backup"]           # the visible tab is repaired
    assert len(fake.tabs["users"]) == 3
    s2 = auth.SheetStore()                                           # a restart reads the backup
    fake.tabs["users"] = [auth.COLUMNS]
    assert set(s2.all()) == {"a@b.co", "v@b.co"}
