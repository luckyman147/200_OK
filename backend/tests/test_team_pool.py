"""The team server's database connection pool. These talk to the real database but write nothing permanent
(temporary tables only, on a pool limited to one connection). Skipped when the database cannot be reached."""
import os
import time
import types
import uuid

import pytest

from app.team import db
from app.team.service import TeamError


@pytest.fixture
def single_pool(monkeypatch):
    """A pool with exactly one connection on the session-mode address, so every borrow reuses the same database session
    and temporary tables are visible between borrows (the transaction pooler may hand out a different session)."""
    db.close_pool()
    db.load_env()
    session_url = os.environ.get("DIRECT_URL")
    if not session_url:
        pytest.skip("DIRECT_URL is not configured")
    monkeypatch.setattr(db, "database_url", lambda: session_url)
    monkeypatch.setattr(db, "POOL_MAX", 1)
    try:
        db.pool()
        gen = db.get_conn(req())
        next(gen)
        finish(gen)
    except Exception as e:  # noqa: BLE001
        db.close_pool()
        pytest.skip(f"database not available: {e}")
    yield
    db.close_pool()


def req():
    return types.SimpleNamespace(state=types.SimpleNamespace())


def borrow(r=None):
    gen = db.get_conn(r or req())
    return gen, next(gen)


def finish(gen):
    try:
        next(gen)
    except StopIteration:
        pass


TABLE = "pool_probe_" + uuid.uuid4().hex[:8]    # unique, and dropped by the test that creates it


def count(conn):
    return conn.execute(f"SELECT count(*) AS n FROM {TABLE}").fetchone()["n"]


def test_pool_reuses_one_connection(single_pool):
    g1, c1 = borrow()
    first = id(c1)
    finish(g1)
    g2, c2 = borrow()
    assert id(c2) == first                                  # the same connection, not a new one each request
    assert db.pool().get_stats()["pool_size"] == 1
    finish(g2)


def test_commit_on_success_and_rollback_on_error(single_pool):
    g, c = borrow()
    c.execute(f"CREATE TEMP TABLE {TABLE}(x int)")
    c.execute(f"INSERT INTO {TABLE} VALUES (1)")
    finish(g)                                               # a finished request commits
    g, c = borrow()
    assert count(c) == 1
    finish(g)
    g, c = borrow()
    c.execute(f"INSERT INTO {TABLE} VALUES (2)")
    with pytest.raises(RuntimeError):
        g.throw(RuntimeError("boom"))                       # a failed request rolls back
    g, c = borrow()
    assert count(c) == 1
    c.execute(f"DROP TABLE {TABLE}")
    finish(g)


def test_an_exhausted_pool_gives_a_clean_503(single_pool, monkeypatch):
    monkeypatch.setattr(db, "ACQUIRE_TIMEOUT", 0.3)
    g1, _c1 = borrow()                                      # the only connection is in use
    started = time.perf_counter()
    with pytest.raises(TeamError) as e:
        borrow()
    assert time.perf_counter() - started < 3
    assert e.value.status == 503
    assert e.value.message == "The team server is busy or cannot reach its database. Try again in a moment."
    finish(g1)


def test_the_wait_for_a_connection_is_recorded_on_the_request(single_pool):
    r = req()
    g, _c = borrow(r)
    assert isinstance(r.state.db_ms, float) and r.state.db_ms >= 0
    finish(g)


def test_a_connection_the_database_closed_is_replaced(single_pool):
    g, c = borrow()
    finish(g)
    c.close()                                               # as if the database or the free server dropped it while idle
    g2, c2 = borrow()
    assert not c2.closed and c2.execute("SELECT 1 AS one").fetchone()["one"] == 1
    finish(g2)
