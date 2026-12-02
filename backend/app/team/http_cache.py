"""Versioning and timing for the team server's replies.

Every successful JSON GET under /team carries an ETag (a fingerprint of the body); a client that sends it back in
If-None-Match gets a tiny 304 when nothing changed. Every /team reply also carries Server-Timing, so the real cost
of a request (and how much of it is waiting for a database connection) can be read from a live reply."""
from __future__ import annotations

import hashlib
import time

from fastapi import FastAPI, Request, Response


def etag_of(body: bytes) -> str:
    """A weak tag: the same data always gives the same tag, different data a different one."""
    return 'W/"' + hashlib.sha256(body).hexdigest()[:16] + '"'


def _taggable(request: Request, response: Response) -> bool:
    path = request.url.path
    return (request.method == "GET" and response.status_code == 200 and path.startswith("/team")
            and not path.endswith("/download") and path != "/team/people"       # files, and typed searches (they carry presence)
            and response.headers.get("content-type", "").startswith("application/json"))


def install(app: FastAPI) -> None:
    @app.middleware("http")
    async def versioning_and_timing(request: Request, call_next):
        started = time.perf_counter()
        response = await call_next(request)
        if not request.url.path.startswith("/team"):
            return response
        if _taggable(request, response):
            body = b"".join([chunk async for chunk in response.body_iterator])
            tag = etag_of(body)
            sent = [t.strip() for t in request.headers.get("if-none-match", "").split(",")]
            if tag in sent:
                response = Response(status_code=304, headers={"ETag": tag})
            else:
                headers = {k: v for k, v in response.headers.items() if k.lower() != "content-length"}
                response = Response(body, status_code=200, headers=headers)
                response.headers["ETag"] = tag
        total = (time.perf_counter() - started) * 1000
        db = float(getattr(request.state, "db_ms", 0.0))   # set by db.get_conn: milliseconds spent getting a connection
        response.headers["Server-Timing"] = f"total;dur={total:.1f}, db;dur={db:.1f}"
        return response
