"""Team API tests. Logic tests run inside a transaction on the real Supabase database and are ROLLED BACK,
so nothing persists. They are skipped when DATABASE_URL is not configured/reachable."""
import time
import uuid

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import HTTPException

from app.team import auth, service
from app.team.service import TeamError

from .fakes import FakeHttp

PK = "A" * 44


# ---- token verification (no database) ----------------------------------------------------------------

def _token(key, **over):
    claims = {"sub": str(uuid.uuid4()), "aud": "authenticated", "exp": int(time.time()) + 600, "email": "a@x.io"}
    claims.update(over)
    return jwt.encode(claims, key, algorithm="ES256", headers={"kid": "k"})


def test_valid_token_accepted():
    k = ec.generate_private_key(ec.SECP256R1())
    claims = auth.verify_token(_token(k), key_resolver=lambda t: k.public_key())
    assert claims["email"] == "a@x.io"


@pytest.mark.parametrize("over", [{"exp": 1}, {"aud": "other"}])
def test_bad_claims_rejected(over):
    k = ec.generate_private_key(ec.SECP256R1())
    with pytest.raises(HTTPException) as e:
        auth.verify_token(_token(k, **over), key_resolver=lambda t: k.public_key())
    assert e.value.status_code == 401


def test_wrong_key_and_none_alg_rejected():
    k, other = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    with pytest.raises(HTTPException):
        auth.verify_token(_token(k), key_resolver=lambda t: other.public_key())
    unsigned = jwt.encode({"sub": "x", "aud": "authenticated", "exp": int(time.time()) + 60}, None, algorithm="none")
    with pytest.raises(HTTPException):
        auth.verify_token(unsigned)


# ---- service logic (rolled-back transaction) ---------------------------------------------------------

@pytest.fixture
def conn():
    from app.team import db
    try:
        c = db.connect()
    except Exception as e:
        pytest.skip(f"database not available: {e}")
    yield c
    c.rollback()
    c.close()


def _user(conn, email, device=True):
    uid = str(uuid.uuid4())
    conn.execute("INSERT INTO auth.users(id, email) VALUES (%s,%s)", (uid, email))
    if device:
        service.register_device(conn, uid, PK, "fp-" + uid[:8], "pc")
    return uid


def test_invite_flow_end_to_end(conn):
    owner, bob = _user(conn, "owner-t@x.io"), _user(conn, "bob-t@x.io")
    ws = service.create_workspace(conn, owner, "Team")["id"]
    assert service.role_of(conn, owner, ws) == "owner"
    inv = service.create_invite(conn, owner, ws, bob, "member")
    assert [i["id"] for i in service.my_invites(conn, bob)] == [inv["id"]]
    assert service.respond_to_invite(conn, bob, inv["id"], True)["status"] == "accepted"
    assert service.role_of(conn, bob, ws) == "member"
    with pytest.raises(TeamError):  # cannot answer twice
        service.respond_to_invite(conn, bob, inv["id"], True)


def test_invite_requires_installed_app(conn):
    owner, ghost = _user(conn, "owner-g@x.io"), _user(conn, "ghost-g@x.io", device=False)
    ws = service.create_workspace(conn, owner, "T")["id"]
    with pytest.raises(TeamError) as e:
        service.create_invite(conn, owner, ws, ghost, "member")
    assert e.value.status == 409


def test_only_the_invitee_can_answer(conn):
    owner, bob, eve = (_user(conn, f"{n}-i@x.io") for n in ("owner", "bob", "eve"))
    ws = service.create_workspace(conn, owner, "T")["id"]
    inv = service.create_invite(conn, owner, ws, bob, "member")
    with pytest.raises(TeamError):
        service.respond_to_invite(conn, eve, inv["id"], True)
    assert service.role_of(conn, eve, ws) is None


def test_members_cannot_invite_and_outsiders_see_404(conn):
    owner, bob, eve, dan = (_user(conn, f"{n}-m@x.io") for n in ("owner", "bob", "eve", "dan"))
    ws = service.create_workspace(conn, owner, "T")["id"]
    service.respond_to_invite(conn, bob, service.create_invite(conn, owner, ws, bob, "member")["id"], True)
    with pytest.raises(TeamError) as e:
        service.create_invite(conn, bob, ws, dan, "member")
    assert e.value.status == 403
    with pytest.raises(TeamError) as e:
        service.members(conn, eve, ws)
    assert e.value.status == 404


def test_declined_and_revoked_invites_cannot_join(conn):
    owner, bob, cat = (_user(conn, f"{n}-d@x.io") for n in ("owner", "bob", "cat"))
    ws = service.create_workspace(conn, owner, "T")["id"]
    i1 = service.create_invite(conn, owner, ws, bob, "member")
    service.respond_to_invite(conn, bob, i1["id"], False)
    assert service.role_of(conn, bob, ws) is None
    i2 = service.create_invite(conn, owner, ws, cat, "member")
    service.revoke_invite(conn, owner, ws, i2["id"])
    with pytest.raises(TeamError):
        service.respond_to_invite(conn, cat, i2["id"], True)


def test_owner_cannot_be_removed_and_people_search_needs_app(conn):
    owner, bob = _user(conn, "owner-s@x.io"), _user(conn, "bobsearch-s@x.io")
    _user(conn, "bobnoapp-s@x.io", device=False)
    ws = service.create_workspace(conn, owner, "T")["id"]
    with pytest.raises(TeamError):
        service.remove_member(conn, owner, ws, owner)
    found = [p["email"] for p in service.search_people(conn, owner, "bob")]
    assert "bobsearch-s@x.io" in found and "bobnoapp-s@x.io" not in found
    with pytest.raises(TeamError):
        service.search_people(conn, owner, "bo")
    assert bob  # silence unused


# ---- secrets must never live in the app folder (it is what gets packaged and installed) -------------

def test_no_server_secrets_in_app_folder():
    import re
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    bad = re.compile(r"sb_secret_|service_role|postgres(ql)?://[^\s\"']*:[^\s\"'@\[]+@")
    hits = []
    for p in list(root.glob("backend/.env*")) + list(root.glob("desktop/.env*")):
        if p.name.endswith(".example"):
            continue
        if bad.search(p.read_text(encoding="utf-8", errors="ignore")):
            hits.append(str(p))
    assert not hits, f"server secrets found in app folder: {hits}"


# ---- accounts proxy (Supabase Auth mocked) ------------------------------------------------------------

def _client(monkeypatch, status, payload):
    import httpx
    from fastapi.testclient import TestClient
    from app.team import accounts
    from app.team.main import app
    monkeypatch.setenv("SUPABASE_URL", "https://x.supabase.co")
    monkeypatch.setenv("SUPABASE_PUBLISHABLE_KEY", "sb_publishable_test")
    seen = {}

    def fake_post(url, json=None, params=None, headers=None, timeout=None):
        seen.update(url=url, params=params, headers=headers)
        return httpx.Response(status, json=payload)
    monkeypatch.setattr(accounts.httpx, "post", fake_post)
    accounts._hits.clear()
    return TestClient(app), seen


def test_login_returns_session_without_leaking_keys(monkeypatch):
    c, seen = _client(monkeypatch, 200, {"access_token": "AT", "refresh_token": "RT", "expires_in": 3600,
                                         "user": {"id": "11111111-1111-4111-8111-111111111111", "email": "a@x.io"}})
    r = c.post("/auth/login", json={"email": "a@x.io", "password": "password123"})
    assert r.status_code == 200 and r.json()["access_token"] == "AT"
    assert seen["params"] == {"grant_type": "password"} and seen["headers"]["apikey"] == "sb_publishable_test"
    assert "sb_" not in r.text


def test_bad_login_is_generic_401_and_throttled(monkeypatch):
    c, _ = _client(monkeypatch, 400, {"error_description": "Invalid login credentials"})
    for _i in range(10):
        assert c.post("/auth/login", json={"email": "a@x.io", "password": "password123"}).status_code == 401
    assert c.post("/auth/login", json={"email": "a@x.io", "password": "password123"}).status_code == 429


def test_signup_with_email_confirmation_on(monkeypatch):
    c, _ = _client(monkeypatch, 200, {"id": "u2", "email": "b@x.io"})
    r = c.post("/auth/signup", json={"email": "b@x.io", "password": "password123"})
    assert r.json()["confirm_email"] is True and r.json()["user"]["id"] == "u2"


# ---- local backend -> remote team server -----------------------------------------------------------------

def test_local_backend_signs_in_remotely_and_forwards(monkeypatch, home):
    import httpx
    from fastapi.testclient import TestClient
    from app import remote
    from app.main import app, TOKEN
    store = {}
    import keyring
    monkeypatch.setattr(keyring, "get_password", lambda s, k: store.get(k))
    monkeypatch.setattr(keyring, "set_password", lambda s, k, v: store.__setitem__(k, v))
    monkeypatch.setattr(keyring, "delete_password", lambda s, k: store.pop(k, None))
    monkeypatch.setenv("COUNCIL_REMOTE_URL", "https://api.example.com")
    remote._access["token"] = None
    calls = []

    def fake_post(url, json=None, timeout=None):
        calls.append(("POST", url))
        return httpx.Response(200, json={"access_token": "AT", "refresh_token": "RT", "expires_in": 3600,
                                         "user": {"id": "11111111-1111-4111-8111-111111111111", "email": "a@x.io"}})

    def fake_request(method, url, json=None, content=None, params=None, timeout=None, headers=None):
        calls.append((method, url, headers["Authorization"]))
        return httpx.Response(200, json=[{"id": "w1"}])
    monkeypatch.setattr(remote, "_http", lambda: FakeHttp(request=fake_request, post=fake_post))
    c = TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"})
    assert c.post("/remote/login", json={"email": "a@x.io", "password": "password123"}).json()["user"]["id"] == "11111111-1111-4111-8111-111111111111"
    assert "AT" not in store[remote.KEYRING_KEY] and "RT" in store[remote.KEYRING_KEY]   # only the refresh token is persisted
    assert c.get("/remote/team/workspaces").json() == [{"id": "w1"}]
    assert calls[-1] == ("GET", "https://api.example.com/team/workspaces", "Bearer AT")
    assert c.get("/remote/team/../auth/login").status_code in (400, 404)
    c.post("/remote/logout")
    assert c.get("/remote/status").json()["signed_in"] is False
    assert c.get("/remote/team/workspaces").status_code == 401    # signed out -> no calls


# ---- files, shares, notifications ------------------------------------------------------------------------

def _team(conn, *names):
    """An owner plus members of one workspace; returns (workspace_id, [user ids])."""
    ids = [_user(conn, f"{n}-f@x.io") for n in names]
    ws = service.create_workspace(conn, ids[0], "T")["id"]
    for u in ids[1:]:
        service.respond_to_invite(conn, u, service.create_invite(conn, ids[0], ws, u, "member")["id"], True)
    return ws, ids


def test_share_notifies_recipient_and_grants_access(conn):
    ws, (owner, bob, eve) = _team(conn, "owner", "bob", "eve")
    f = service.create_file(conn, owner, ws, "Plan.pdf", 2048, "application/pdf", f"{ws}/x1")
    assert service.share_file(conn, owner, f["id"], [bob], "please review")["shared"] == 1
    n = service.list_notifications(conn, bob, unread=True)
    shared = [x for x in n if x["type"] == "file_shared"]
    assert len(shared) == 1 and "owner-f@x.io" in shared[0]["title"]
    assert shared[0]["resource_id"] == f["id"] and "Plan.pdf" in shared[0]["body"] and "2.0 KB" in shared[0]["body"]
    assert service.file_for_download(conn, bob, f["id"])["path"] == f"{ws}/x1"
    with pytest.raises(TeamError) as e:                       # a member who was not shared with cannot download
        service.file_for_download(conn, eve, f["id"])
    assert e.value.status == 404
    assert service.share_file(conn, owner, f["id"], [bob], None)["shared"] == 0   # no duplicate share or ping


def test_share_rules(conn):
    ws, (owner, bob, eve) = _team(conn, "owner", "bob", "eve")
    outsider = _user(conn, "out-f@x.io")
    f = service.create_file(conn, owner, ws, "a.txt", 1, None, f"{ws}/x2")
    with pytest.raises(TeamError):                            # only workspace members can receive
        service.share_file(conn, owner, f["id"], [outsider], None)
    service.share_file(conn, owner, f["id"], [bob], None)
    with pytest.raises(TeamError):                            # a plain member cannot re-share someone else's file
        service.share_file(conn, bob, f["id"], [eve], None)
    with pytest.raises(TeamError):
        service.share_file(conn, owner, f["id"], [], None)
    with pytest.raises(TeamError):
        service.create_file(conn, outsider, ws, "x", 1, None, "p")   # outsiders cannot upload


def test_notifications_read_state_and_isolation(conn):
    ws, (owner, bob) = _team(conn, "owner", "bob")
    f = service.create_file(conn, owner, ws, "a.txt", 1, None, f"{ws}/x3")
    service.share_file(conn, owner, f["id"], [bob], None)
    nid = service.list_notifications(conn, bob, unread=True)[0]["id"]
    assert service.mark_read(conn, owner, nid) == 0           # someone else cannot mark it read
    assert service.mark_read(conn, bob, nid) == 1
    assert nid not in [x["id"] for x in service.list_notifications(conn, bob, unread=True)]
    assert nid in [x["id"] for x in service.list_notifications(conn, bob)]
    assert service.list_notifications(conn, owner, unread=True) == [] or all(
        x["type"] != "file_shared" for x in service.list_notifications(conn, owner))


def test_invite_creates_notification(conn):
    owner, bob = _user(conn, "owner-n@x.io"), _user(conn, "bob-n@x.io")
    ws = service.create_workspace(conn, owner, "Acme")["id"]
    service.create_invite(conn, owner, ws, bob, "member")
    n = service.list_notifications(conn, bob, unread=True)
    assert n[0]["type"] == "invite" and "Acme" in n[0]["title"]


def test_file_names_are_sanitised():
    bs = chr(92)
    for evil in ("../../etc/passwd", "a/b" + bs + "c", "x:y*z?.txt"):
        out = service.clean_name(evil)
        assert "/" not in out and bs not in out and ":" not in out and not out.startswith(".")
    assert service.clean_name("Plan v2.pdf") == "Plan v2.pdf"
    with pytest.raises(TeamError):
        service.clean_name("  ..  ")
    assert service.human_size(2048) == "2.0 KB" and service.human_size(5 * 1024 * 1024) == "5.0 MB"


def test_storage_round_trip_is_private_and_cleans_up():
    from app.team import storage
    path = f"selftest/{uuid.uuid4()}"
    try:
        storage.put(path, b"hello", "text/plain")
    except TeamError as e:
        pytest.skip(f"storage not available: {e.message}")
    try:
        assert storage.get(path) == b"hello"
        import httpx, os
        pub = httpx.get(os.environ["SUPABASE_URL"] + f"/storage/v1/object/public/files/{path}")
        assert pub.status_code >= 400                          # the bucket is not public
    finally:
        storage.delete(path)


def test_upload_endpoint_end_to_end(conn, monkeypatch):
    from fastapi.testclient import TestClient
    from app.team import main, storage
    from app.team.auth import current_user
    import contextlib
    from app.team.db import conn_source, get_conn
    ws, (owner, bob) = _team(conn, "owner", "bob")
    stored = {}
    monkeypatch.setattr(storage, "put", lambda p, d, m: stored.__setitem__(p, d))
    monkeypatch.setattr(storage, "get", lambda p: stored[p])
    who = {"id": owner}
    main.app.dependency_overrides[current_user] = lambda: {"id": who["id"], "email": None}
    main.app.dependency_overrides[get_conn] = lambda: conn
    main.app.dependency_overrides[conn_source] = lambda: (lambda: contextlib.nullcontext(conn))  # the test's own rolled-back transaction
    try:
        c = TestClient(main.app)
        r = c.post(f"/team/workspaces/{ws}/files?name=Report.pdf", content=b"%PDF-data", headers={"content-type": "application/pdf"})
        assert r.status_code == 200, r.text
        fid = r.json()["id"]
        assert c.post(f"/team/files/{fid}/share", json={"to_user_ids": [bob], "message": "hi"}).json() == {"shared": 1}
        who["id"] = bob
        d = c.get(f"/team/files/{fid}/download")
        assert d.status_code == 200 and d.content == b"%PDF-data"
        assert "Report.pdf" in d.headers["content-disposition"] and d.headers["x-content-type-options"] == "nosniff"
        assert "file_shared" in [n["type"] for n in c.get("/team/notifications?unread=true").json()]
        who["id"] = str(uuid.uuid4())                          # a stranger
        assert c.get(f"/team/files/{fid}/download").status_code == 404
        who["id"] = owner
        monkeypatch.setattr(service, "MAX_FILE_BYTES", 4)
        assert c.post(f"/team/workspaces/{ws}/files?name=big.bin", content=b"12345678").status_code == 413
        assert c.post(f"/team/workspaces/{ws}/files?name=none.bin", content=b"").status_code == 422
    finally:
        main.app.dependency_overrides.clear()


def test_device_registration_and_heartbeat(monkeypatch):
    import base64, httpx, keyring
    from app import remote
    store = {}
    monkeypatch.setattr(keyring, "get_password", lambda s, k: store.get(k))
    monkeypatch.setattr(keyring, "set_password", lambda s, k, v: store.__setitem__(k, v))
    monkeypatch.setenv("COUNCIL_REMOTE_URL", "https://api.example.com")
    remote._access["token"] = "AT"
    a, b = remote.device_identity(), remote.device_identity()
    assert a == b                                                   # created once, then reused
    assert len(base64.b64decode(a["public_key"])) == 32 and len(a["fingerprint"]) == 32
    sent = []

    def fake_request(method, url, json=None, content=None, params=None, timeout=None, headers=None):
        sent.append((method, url.replace("https://api.example.com", ""), json))
        if url.endswith("/heartbeat") and not any(m == "POST" and u == "/team/devices" for m, u, _ in sent):
            return httpx.Response(404, json={"detail": "Unknown device: register it first"})
        return httpx.Response(200, json={"ok": True})
    monkeypatch.setattr(remote, "_http", lambda: FakeHttp(request=fake_request))
    remote.heartbeat()                                              # unknown to the server -> registers it
    assert [(m, u) for m, u, _ in sent] == [("POST", f"/team/devices/{a['fingerprint']}/heartbeat"), ("POST", "/team/devices")]
    assert sent[1][2]["public_key"] == a["public_key"] and "private" not in str(sent[1][2])   # private key never leaves
    remote.heartbeat()                                              # known now -> a single heartbeat call
    assert len(sent) == 3
