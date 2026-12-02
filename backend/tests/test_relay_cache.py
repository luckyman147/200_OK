"""The local relay's versioned in-memory cache: what is served from memory, when it refreshes, and when it must not."""
import hashlib
import json
import threading
import uuid

import httpx
import pytest

from app import db, pipeline, planshare, remote
from app.schema import Plan
from app.teamcache import TeamCache

from .fakes import FakeHttp

URL = "https://api.example.com"
ACCOUNT_A, ACCOUNT_B = str(uuid.uuid4()), str(uuid.uuid4())
PATH = "/remote/team/workspaces"


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class FakeTeam:
    """Stands in for httpx.request: serves GETs with an ETag (and 304s), counts calls, can hold or fail replies."""

    def __init__(self):
        self.calls = []                      # (method, path, headers, json)
        self.data = {}                       # path -> JSON value served on GET (default [])
        self.status = {}                     # path -> forced status for GET
        self.unauthorized_once = set()       # Authorization values that get one 401 first
        self.block = None                    # a threading.Event: GETs wait for it
        self.users = {}

    def __call__(self, method, url, *, json=None, content=None, params=None, timeout=None, headers=None):
        path = url.replace(URL, "")
        h = dict(headers or {})
        self.calls.append((method, path, h, json))
        if method != "GET":
            if path.endswith("/plans"):
                return httpx.Response(200, json={"id": "s1", "version": 1, "existing": False})
            return httpx.Response(200, json={"ok": True})
        reply = self._get_reply(path, h)
        if self.block is not None:
            self.block.wait(10)                 # the reply is already decided; it is only delivered late
        return reply

    def _get_reply(self, path, h):
        if h.get("Authorization") in self.unauthorized_once:
            self.unauthorized_once.discard(h["Authorization"])
            return httpx.Response(401, json={"detail": "Invalid token"})
        if path in self.status:
            return httpx.Response(self.status[path], json={"detail": "x"})
        if path.endswith("/download"):
            return httpx.Response(200, content=b"file bytes", headers={"content-type": "application/octet-stream"})
        if path == "/team/text":
            return httpx.Response(200, content=b"hello", headers={"content-type": "text/plain"})
        body = json_dumps(self.data.get(path, []))
        tag = 'W/"' + hashlib.sha256(body).hexdigest()[:16] + '"'
        if h.get("If-None-Match") == tag:
            return httpx.Response(304, headers={"ETag": tag})
        return httpx.Response(200, content=body, headers={"content-type": "application/json", "ETag": tag})

    def gets(self, path):
        return [c for c in self.calls if c[0] == "GET" and c[1] == path]


def json_dumps(v):
    return json.dumps(v).encode()


@pytest.fixture
def relay(home, monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import TOKEN, app
    monkeypatch.setenv("COUNCIL_REMOTE_URL", URL)
    clock, fake = Clock(), FakeTeam()
    monkeypatch.setattr(remote, "cache", TeamCache(clock))
    monkeypatch.setattr(remote, "_http", lambda: FakeHttp(request=fake))
    monkeypatch.setitem(remote._access, "token", "AT")
    monkeypatch.setitem(remote._account, "id", ACCOUNT_A)
    c = TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"})
    c.fake, c.clock = fake, clock
    yield c
    remote.wait_idle()


def test_second_read_is_served_from_memory(relay):
    relay.fake.data["/team/workspaces"] = [{"id": "w1"}]
    a = relay.get(PATH)
    assert a.status_code == 200 and a.headers["x-cache"] == "miss" and a.json() == [{"id": "w1"}]
    b = relay.get(PATH)
    assert b.headers["x-cache"] == "hit" and b.json() == [{"id": "w1"}]
    assert len(relay.fake.gets("/team/workspaces")) == 1                 # the second read never reached the server
    assert a.headers["x-data-version"] == b.headers["x-data-version"] and a.headers["x-data-version"].startswith('W/"')


def test_a_stale_read_is_instant_and_refreshes_in_the_background(relay):
    relay.fake.data["/team/workspaces"] = ["old"]
    relay.get(PATH)
    relay.clock.t += 20                                                   # past the 15 s fresh window
    relay.fake.data["/team/workspaces"] = ["new"]
    stale = relay.get(PATH)
    assert stale.headers["x-cache"] == "stale" and stale.json() == ["old"]   # answered at once with what it had
    remote.wait_idle()
    second = relay.fake.gets("/team/workspaces")[1]
    assert second[2].get("If-None-Match", "").startswith('W/"')            # the refresh re-asked with the stored version
    now = relay.get(PATH)
    assert now.headers["x-cache"] == "hit" and now.json() == ["new"]
    relay.clock.t += 20                                                   # nothing changed this time: a 304 keeps it
    assert relay.get(PATH).headers["x-cache"] == "stale"
    remote.wait_idle()
    again = relay.get(PATH)
    assert again.headers["x-cache"] == "hit" and again.json() == ["new"]


def test_an_expired_entry_is_fetched_before_answering(relay):
    relay.fake.data["/team/workspaces"] = ["old"]
    relay.get(PATH)
    relay.clock.t += 700                                                  # past the 10 minute limit
    relay.fake.data["/team/workspaces"] = ["new"]
    r = relay.get(PATH)
    assert r.headers["x-cache"] == "miss" and r.json() == ["new"] and len(relay.fake.gets("/team/workspaces")) == 2


def test_a_failed_refresh_keeps_the_stale_entry(relay):
    relay.fake.data["/team/workspaces"] = ["old"]
    relay.get(PATH)
    relay.clock.t += 20
    relay.fake.status["/team/workspaces"] = 500
    assert relay.get(PATH).json() == ["old"]
    remote.wait_idle()
    again = relay.get(PATH)
    assert again.headers["x-cache"] == "stale" and again.json() == ["old"]   # the server's error never replaced good data


def test_fresh_mode_always_asks_the_server_with_the_stored_version(relay):
    relay.fake.data["/team/workspaces"] = ["a"]
    relay.get(PATH)
    r = relay.get(PATH, headers={"X-Cache-Mode": "fresh"})
    assert r.headers["x-cache"] == "fresh" and r.json() == ["a"]
    calls = relay.fake.gets("/team/workspaces")
    assert len(calls) == 2 and calls[1][2].get("If-None-Match", "").startswith('W/"')   # an unchanged answer is a cheap 304
    relay.fake.data["/team/workspaces"] = ["b"]
    assert relay.get(PATH, headers={"X-Cache-Mode": "fresh"}).json() == ["b"]            # and a change shows up at once
    assert relay.get(PATH).json() == ["b"]                                                # the entry was refreshed too


def test_a_write_clears_the_accounts_entries_but_a_heartbeat_does_not(relay):
    relay.get(PATH)
    assert relay.get(PATH).headers["x-cache"] == "hit"
    assert relay.post("/remote/team/notifications/n1/read", json={}).status_code == 200
    assert relay.get(PATH).headers["x-cache"] == "miss"                   # a real write: forget it, ask again
    assert relay.get(PATH).headers["x-cache"] == "hit"
    relay.post("/remote/team/devices/fp1/heartbeat", json={})
    relay.post("/remote/team/devices", json={"public_key": "x", "fingerprint": "f"})
    relay.post("/remote/team/plans/summary", json={"ids": []})
    assert relay.get(PATH).headers["x-cache"] == "hit"                    # these change nothing a cached list shows


def test_a_refresh_in_flight_during_a_write_cannot_store_old_data(relay):
    relay.fake.data["/team/workspaces"] = ["before"]
    relay.get(PATH)
    relay.clock.t += 20
    relay.fake.data["/team/workspaces"] = ["mid"]                          # the server has newer data than the cache
    relay.fake.block = threading.Event()
    assert relay.get(PATH).headers["x-cache"] == "stale"                   # the refresh starts; its 200 reply is held
    relay.post("/remote/team/notifications/n1/read", json={})              # a write happens meanwhile
    relay.fake.block.set()                                                 # the reply (computed before the write) arrives now
    remote.wait_idle()
    relay.fake.block = None
    relay.fake.data["/team/workspaces"] = ["after"]
    r = relay.get(PATH)
    assert r.headers["x-cache"] == "miss" and r.json() == ["after"]       # the pre-write reply was discarded, not stored


def test_accounts_never_share_entries_and_sign_out_leaves_nothing(relay):
    relay.fake.data["/team/workspaces"] = ["A's"]
    relay.get(PATH)
    remote.activate(ACCOUNT_B)                                            # a different account on this computer
    relay.fake.data["/team/workspaces"] = ["B's"]
    r = relay.get(PATH)
    assert r.headers["x-cache"] == "miss" and r.json() == ["B's"]
    assert relay.post("/remote/logout").status_code == 200
    assert remote.cache.size() == 0
    assert relay.get(PATH).status_code == 401                             # signed out: nothing is served from memory


def test_errors_downloads_searches_and_non_json_are_never_cached(relay):
    relay.fake.status["/team/missing"] = 404
    for path in ("/remote/team/missing", "/remote/team/files/f1/download", "/remote/team/people?q=abc", "/remote/team/text"):
        relay.get(path)
        relay.get(path)
    for p in ("/team/missing", "/team/files/f1/download", "/team/people", "/team/text"):
        assert len(relay.fake.gets(p)) == 2, p                            # every read went to the server
    assert remote.cache.size() == 0


def test_a_401_still_refreshes_the_token_and_retries_with_the_cache_in_place(relay, monkeypatch):
    relay.fake.unauthorized_once.add("Bearer AT")
    relay.fake.data["/team/workspaces"] = ["ok"]
    monkeypatch.setattr(remote, "_refresh", lambda: remote._access.__setitem__("token", "AT2") or True)
    r = relay.get(PATH)
    assert r.status_code == 200 and r.json() == ["ok"]
    assert relay.get(PATH).headers["x-cache"] == "hit"


def test_patch_is_relayed_with_its_body_and_invalidates(relay):
    relay.get(PATH)
    r = relay.patch("/remote/team/notes/n1", json={"text": "edited"})
    assert r.status_code == 200                                           # it was refused with 405 before
    method, path, _h, body = relay.fake.calls[-1]
    assert (method, path, body) == ("PATCH", "/team/notes/n1", {"text": "edited"})
    assert relay.get(PATH).headers["x-cache"] == "miss"


def test_sharing_a_plan_and_importing_notes_invalidate(relay):
    pid = uuid.uuid4().hex[:10]
    db.x("INSERT INTO projects(id,name,description,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
         (pid, "P", "d", "planned", db.now(), db.now()))
    pipeline.add_plan_version(pid, Plan.model_validate({"name": "P", "pitch": "p", "features": [{"title": "f", "priority": "must"}]}), "council")
    plans_path = "/remote/team/workspaces/ws1/plans"
    relay.get(plans_path)
    assert relay.get(plans_path).headers["x-cache"] == "hit"
    planshare.share(pid, "ws1", None)                                    # a local action that changes server data
    assert relay.get(plans_path).headers["x-cache"] == "miss"


def test_the_browser_may_read_the_cache_headers(relay):
    r = relay.get(PATH, headers={"Origin": "http://127.0.0.1:5173"})
    exposed = r.headers.get("access-control-expose-headers", "").lower()
    assert "x-cache" in exposed and "x-data-version" in exposed


def test_one_http_client_is_built_once_and_reused_for_every_call(home, monkeypatch):
    # Building an httpx client costs about 1.4 s on Windows (it loads the certificate bundle), so it must happen once,
    # not on every call to the team server: that cost was added to every read, heartbeat and notification poll.
    built, seen = [], []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, json={"ok": True})

    class Counting(httpx.Client):
        def __init__(self, *a, **kw):
            built.append(1)
            kw["transport"] = httpx.MockTransport(handler)
            super().__init__(*a, **kw)
    monkeypatch.setattr(remote.httpx, "Client", Counting)
    monkeypatch.setattr(remote, "_http_client", None)
    monkeypatch.setenv("COUNCIL_REMOTE_URL", URL)
    monkeypatch.setitem(remote._access, "token", "AT")
    monkeypatch.setitem(remote._account, "id", ACCOUNT_A)
    for path in ("/team/a", "/team/b", "/team/c"):
        assert remote.request("GET", path).status_code == 200
    assert remote._post("/auth/login", {"email": "a@x.io", "password": "password123"}).status_code == 200
    assert len(built) == 1 and len(seen) == 4                       # one client, four calls through it


@pytest.mark.parametrize("refusal", [403, 404])
def test_a_refusal_during_a_background_refresh_removes_the_old_entry(relay, refusal):
    """Someone removed this person from a workspace (or deleted a plan): the old copy must not stay on screen."""
    relay.fake.data["/team/workspaces"] = ["old"]
    relay.get(PATH)
    relay.clock.t += 20
    relay.fake.status["/team/workspaces"] = refusal
    assert relay.get(PATH).headers["x-cache"] == "stale"                  # answered at once; the refusal is learned next
    remote.wait_idle()
    nxt = relay.get(PATH)
    assert nxt.status_code == refusal and nxt.headers["x-cache"] == "miss"  # the old copy is gone: the server's answer shows


def test_a_refusal_on_a_fresh_read_removes_the_old_entry_too(relay):
    relay.fake.data["/team/workspaces"] = ["old"]
    relay.get(PATH)
    relay.fake.status["/team/workspaces"] = 403
    assert relay.get(PATH, headers={"X-Cache-Mode": "fresh"}).status_code == 403
    relay.fake.status.pop("/team/workspaces")
    assert relay.get(PATH).headers["x-cache"] == "miss"                    # nothing old was kept


@pytest.mark.asyncio
async def test_a_slow_team_server_does_not_freeze_the_rest_of_the_app(relay):
    """The team server can take up to a minute to wake: while a read waits for it, other screens must keep answering."""
    import asyncio
    import time
    from app.main import TOKEN, app
    relay.fake.block = threading.Event()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://local", headers={"Authorization": f"Bearer {TOKEN}"}) as c:
        started = time.perf_counter()
        slow = asyncio.create_task(c.get(PATH))
        await asyncio.sleep(0.3)                                           # the read is now waiting for the team server
        other = await asyncio.wait_for(c.get("/health"), timeout=5)
        waited = time.perf_counter() - started                             # measured from before the slow read began
        relay.fake.block.set()
        await slow
    assert other.status_code == 200 and waited < 2.0, f"another request had to wait {waited:.1f} s for the team server"
