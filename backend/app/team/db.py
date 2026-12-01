"""Postgres connection for the team API (Supabase transaction pooler friendly)."""
from __future__ import annotations

import os
import re
from typing import Iterator

import psycopg
from psycopg.rows import dict_row

from .env import load_env


def database_url() -> str:
    load_env()
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL is not set")
    return re.sub(r"[?&]pgbouncer=true", "", url)  # a Prisma flag psycopg rejects


def connect() -> psycopg.Connection:
    # prepare_threshold=None: the transaction pooler cannot keep server-side prepared statements.
    return psycopg.connect(database_url(), prepare_threshold=None, row_factory=dict_row, connect_timeout=10)


def get_conn() -> Iterator[psycopg.Connection]:
    """FastAPI dependency: one transaction per request, committed on success."""
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
