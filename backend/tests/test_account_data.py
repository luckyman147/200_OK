"""Sessions belong to the signed-in account: separate database per account, an explicit one-off import of the
earlier shared sessions, and switching on sign in / sign out."""
import os
import tempfile
import time
import uuid

os.environ["COUNCIL_DATA"] = tempfile.mkdtemp(prefix="council-acct-test-")   # before the app is imported
os.environ["COUNCIL_TOKEN"] = "t0k"
os.environ["COUNCIL_NO_WARMUP"] = "1"

import httpx  # noqa: E402
import pytest  # noqa: E402

from app import db, remote  # noqa: E402

from .fakes import FakeHttp  # noqa: E402

A, B = str(uuid.uuid4()), str(uuid.uuid4())


def add_project(name):
    now = time.time()
    db.x("INSERT INTO projects(id,name,description,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
         (str(uuid.uuid4()), name, "d", "draft", now, now))


def names():
    return sorted(r["name"] for r in db.q("SELECT name FROM projects"))


def test_each_account_sees_only_its_own_sessions(home):
    db.use_account(A)
    add_project("A's plan")
    db.use_account(B)
    assert names() == []                       # a new account starts empty
    add_project("B's plan")
    db.use_account(A)
    assert names() == ["A's plan"]             # and nothing leaks back
    db.use_account(None)
    assert names() == []                       # the shared database is separate again
    assert (home / "accounts" / A / "council.db").is_file() and (home / "accounts" / B / "council.db").is_file()


def test_account_ids_cannot_escape_the_data_folder(home):
    for bad in ("..", "../x", "a/b", "", "not-a-uuid", A + "/.."):
        if bad:
            with pytest.raises(ValueError):
                db.use_account(bad)
    assert db.DB_PATH == home / "council.db"   # a rejected id changes nothing


def test_projects_folder_default_is_per_account(home):
    shared = db.get_settings()["projects_root"]
    db.use_account(A)
    mine = db.get_settings()["projects_root"]
    assert mine != shared and A in mine
    db.use_account(None)
    assert db.get_settings()["projects_root"] == shared


def test_earlier_sessions_are_imported_only_on_request_and_never_moved(home):
    add_project("Old one")
    add_project("Old two")                      # saved before accounts existed, in the shared database
    db.use_account(A)
    assert db.legacy_info() == {"available": True, "projects": 2}
    assert names() == []                        # not attached to anyone automatically
    assert db.import_legacy() == 2
    assert names() == ["Old one", "Old two"]
    assert db.legacy_info()["available"] is False   # this account has sessions now
    with pytest.raises(ValueError):
        db.import_legacy()                      # no merging into an account that already has sessions
    db.use_account(None)
    assert names() == ["Old one", "Old two"]    # the original stays where it was
    db.use_account(B)                           # a different, empty account may import its own copy
    assert db.import_legacy() == 2 and names() == ["Old one", "Old two"]


def test_import_keeps_the_accounts_own_settings(home):
    db.set_settings({"language": "fr"})         # shared database
    add_project("Old")
    db.use_account(A)
    db.set_settings({"language": "ar"})
    db.import_legacy()
    assert db.get_settings()["language"] == "ar"


# ---- through the real routes ---------------------------------------------------------------------------

@pytest.fixture
def client(home, monkeypatch):
    import keyring
    from fastapi.testclient import TestClient
    from app.main import TOKEN, app
    store = {}
    monkeypatch.setattr(keyring, "get_password", lambda s, k: store.get(k))
    monkeypatch.setattr(keyring, "set_password", lambda s, k, v: store.__setitem__(k, v))
    monkeypatch.setattr(keyring, "delete_password", lambda s, k: store.pop(k, None))
    monkeypatch.setenv("COUNCIL_REMOTE_URL", "https://api.example.com")
    remote._access["token"] = None
    state = {"user": A}

    def fake_post(url, json=None, timeout=None):
        return httpx.Response(200, json={"access_token": "AT", "refresh_token": "RT", "expires_in": 3600,
                                         "user": {"id": state["user"], "email": "x@x.io"}})

    def fake_request(method, url, json=None, content=None, params=None, timeout=None, headers=None):
        return httpx.Response(200, json={"ok": True})
    monkeypatch.setattr(remote, "_http", lambda: FakeHttp(request=fake_request, post=fake_post))
    c = TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"})
    c.state = state
    return c


def login(c, uid):
    c.state["user"] = uid
    assert c.post("/remote/login", json={"email": "x@x.io", "password": "password123"}).status_code == 200


def test_sign_in_and_out_switch_the_data_on_screen(client, home):
    add_project("shared one")
    login(client, A)
    assert str(home / "accounts" / A) in client.get("/health").json()["db"]
    add_project("A's plan")
    client.post("/remote/logout")
    assert names() == ["shared one"]
    login(client, B)
    assert names() == []                                      # B does not see A's session
    client.post("/remote/logout")
    login(client, A)
    assert names() == ["A's plan"]                            # A gets theirs back on the next sign in


def test_status_offers_the_import_to_an_empty_account(client, home):
    add_project("Old")
    login(client, A)
    assert client.get("/remote/status").json()["legacy"] == {"available": True, "projects": 1}
    assert client.post("/remote/legacy/import").json() == {"imported": 1}
    assert client.get("/remote/status").json()["legacy"]["available"] is False
    assert client.post("/remote/legacy/import").status_code == 409


def test_cannot_switch_account_while_a_step_is_running(client, home, monkeypatch):
    login(client, A)
    add_project("A's plan")
    monkeypatch.setattr(remote.lifecycle, "active_runs", lambda: 1)
    r = client.post("/remote/logout")
    assert r.status_code == 409 and "still running" in r.json()["detail"]
    assert client.get("/remote/status").json()["signed_in"] is True      # still signed in, nothing switched
    client.state["user"] = B
    assert client.post("/remote/login", json={"email": "x@x.io", "password": "password123"}).status_code == 409
    assert names() == ["A's plan"]
    monkeypatch.setattr(remote.lifecycle, "active_runs", lambda: 0)
    assert client.post("/remote/logout").status_code == 200


def test_startup_opens_the_saved_accounts_database(client, home, monkeypatch):
    login(client, A)
    add_project("A's plan")
    db.use_account(None)                                       # simulate a fresh process start
    monkeypatch.setitem(remote._account, "id", None)
    monkeypatch.delenv("COUNCIL_NO_ACCOUNT", raising=False)
    remote.startup()
    assert names() == ["A's plan"] and remote._account["id"] == A
