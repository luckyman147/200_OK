"""Postgres connections for the team API (Supabase transaction pooler friendly).

Requests borrow a connection from a small pool instead of opening one each time: opening a connection costs a TLS
handshake and a login, which on a small free server is most of the time a simple request takes."""
from __future__ import annotations

import os
import re
import threading
import time
from contextlib import contextmanager
from typing import Callable, ContextManager, Iterator, Optional

import psycopg
from fastapi import Depends, Request
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool, PoolTimeout

from .env import load_env
from .service import TeamError

POOL_MAX = 5
ACQUIRE_TIMEOUT = 10.0  # seconds a request waits for a free connection before it gets a 503
BUSY_MESSAGE = "The team server is busy or cannot reach its database. Try again in a moment."
_pool: Optional[ConnectionPool] = None
_pool_lock = threading.Lock()


def database_url() -> str:
    load_env()
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL is not set")
    return re.sub(r"[?&]pgbouncer=true", "", url)  # a Prisma flag psycopg rejects


def connect() -> psycopg.Connection:
    # prepare_threshold=None: the transaction pooler cannot keep server-side prepared statements.
    return psycopg.connect(database_url(), prepare_threshold=None, row_factory=dict_row, connect_timeout=10)


def pool() -> ConnectionPool:
    """The process-wide pool, created and opened on first use (opening does not wait for the first connection)."""
    global _pool
    with _pool_lock:
        if _pool is None:
            # prepare_threshold=None: the transaction pooler cannot keep server-side prepared statements.
            _pool = ConnectionPool(
                database_url(), min_size=1, max_size=POOL_MAX, timeout=ACQUIRE_TIMEOUT, max_lifetime=300, max_idle=120,
                kwargs={"prepare_threshold": None, "row_factory": dict_row, "connect_timeout": 10},
                check=ConnectionPool.check_connection, open=False, name="team")  # a dead connection is replaced, never handed out
            _pool.open(wait=False)
        return _pool


def close_pool() -> None:
    global _pool
    with _pool_lock:
        p, _pool = _pool, None
    if p is not None:
        p.close()


@contextmanager
def borrow(request: Request) -> Iterator[psycopg.Connection]:
    """Borrow a connection for a block of work. Committed when the block ends well, rolled back when it fails. The time
    spent waiting for the connection is recorded for the Server-Timing header."""
    started = time.perf_counter()
    try:
        with pool().connection(timeout=ACQUIRE_TIMEOUT) as conn:
            request.state.db_ms = (time.perf_counter() - started) * 1000
            yield conn
    except PoolTimeout:
        raise TeamError(503, BUSY_MESSAGE)


def get_conn(request: Request) -> Iterator[psycopg.Connection]:
    """FastAPI dependency: a connection for the whole request. Use it as `Conn` (below)."""
    with borrow(request) as conn:
        yield conn


# scope="function": the connection is committed and returned as soon as the route function ends, BEFORE the answer is
# sent. With the default scope the commit ran after the answer had gone out, so a quick re-read could miss the change.
Conn = Depends(get_conn, scope="function")


def conn_source(request: Request) -> Callable[[], ContextManager[psycopg.Connection]]:
    """FastAPI dependency for routes that must hold a connection only for part of the request (file transfers):
    `with source() as conn:` borrows one for exactly that block."""
    return lambda: borrow(request)
