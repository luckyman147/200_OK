"""When a team request holds a pooled connection: the write is committed before the answer is sent, and a file
transfer never holds a connection while it waits on a slow client or on file storage. No database needed."""
import contextlib
import types

import pytest
from fastapi import Depends, FastAPI

from app.team import db


class FakePool:
    """Records the order of events: borrowed, committed, returned."""

    def __init__(self, events):
        self.events = events

    @contextlib.contextmanager
    def connection(self, timeout=None):
        self.events.append("borrowed")
        try:
            yield types.SimpleNamespace()
            self.events.append("committed")          # psycopg_pool commits when the block ends without an error
        except Exception:
            self.events.append("rolled back")
            raise
        finally:
            self.events.append("returned")


@pytest.fixture
def events(monkeypatch):
    ev = []
    monkeypatch.setattr(db, "pool", lambda: FakePool(ev))
    return ev


@pytest.mark.asyncio
async def test_a_write_is_committed_before_the_answer_is_sent(events):
    import httpx
    app = FastAPI()

    @app.post("/write")
    def write(conn=db.Conn):
        events.append("handler")
        return {"ok": True}

    seen = []

    async def wrapped(scope, receive, send):
        async def send2(message):
            if message["type"] == "http.response.start":
                seen.append(list(events))
            await send(message)
        await app(scope, receive, send2)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=wrapped), base_url="http://t") as c:
        assert (await c.post("/write")).status_code == 200
    assert seen and "committed" in seen[0], f"the answer left before the commit: {seen[0] if seen else None}"


def test_every_team_route_commits_before_it_answers():
    """Depends(get_conn) without scope='function' commits only after the answer has gone out (a quick re-read can miss the change)."""
    from app.team import main
    offenders = []
    for route in main.app.routes:
        dependant = getattr(route, "dependant", None)
        for d in (dependant.dependencies if dependant else []):
            if d.call is db.get_conn and d.scope != "function":
                offenders.append(route.path)
    assert not offenders, offenders


def test_the_download_fetches_the_file_with_no_connection_checked_out(events, monkeypatch):
    from fastapi.testclient import TestClient
    from app.team import main, service, storage
    from app.team.auth import current_user

    monkeypatch.setattr(service, "file_for_download", lambda conn, uid, fid: events.append("lookup") or {"path": "p", "mime": "x/y", "name": "n.txt"})
    monkeypatch.setattr(storage, "get", lambda p: events.append("storage.get") or b"data")
    main.app.dependency_overrides[current_user] = lambda: {"id": "u1", "email": None}
    try:
        c = TestClient(main.app)
        assert c.get("/team/files/f1/download").content == b"data"
    finally:
        main.app.dependency_overrides.clear()
    assert events.index("returned", events.index("lookup")) < events.index("storage.get"), \
        f"the download held a connection while fetching the file: {events}"


@pytest.mark.asyncio
async def test_an_upload_takes_no_connection_while_its_body_is_still_arriving(events, monkeypatch):
    """A slow client must not tie up one of the few connections: the borrow happens only once all the bytes are here."""
    import httpx
    from app.team import main, service, storage
    from app.team.auth import current_user

    monkeypatch.setattr(service, "create_file", lambda conn, uid, ws, name, size, mime, path: events.append("create_file") or {"id": "f1"})
    monkeypatch.setattr(storage, "put", lambda p, d, m: events.append("storage.put"))
    main.app.dependency_overrides[current_user] = lambda: {"id": "u1", "email": None}

    async def slow_body():
        for part in (b"aa", b"bb", b"cc"):
            events.append("body part sent")
            yield part

    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://t") as c:
            r = await c.post("/team/workspaces/w1/files?name=a.txt", content=slow_body())
    finally:
        main.app.dependency_overrides.clear()
    assert r.status_code == 200, r.text
    last_part = len(events) - 1 - events[::-1].index("body part sent")
    assert events.index("borrowed") > last_part, f"a connection was borrowed before the body had arrived: {events}"
    assert events.index("create_file") < events.index("storage.put") < events.index("committed")  # one transaction: rolled back if storage fails
