"""Supabase Storage (private bucket) used by the backend only. The bucket is never exposed: files reach people
through authenticated API calls, never through public or signed URLs."""
from __future__ import annotations

import os

import httpx

from .env import load_env
from .service import TeamError


def _cfg() -> tuple[str, str, str]:
    load_env()
    url, key = os.environ.get("SUPABASE_URL"), os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
    if not url or not key:
        raise TeamError(503, "File storage is not configured on the server")
    return url.rstrip("/") + "/storage/v1", key, os.environ.get("SUPABASE_STORAGE_BUCKET", "files")


def _headers(key: str, extra: dict | None = None) -> dict:
    # Secret keys (sb_secret_...) go in the apikey header; only legacy JWT keys are also sent as a bearer token.
    h = {"apikey": key}
    if key.count(".") == 2:
        h["Authorization"] = f"Bearer {key}"
    return {**h, **(extra or {})}


def put(path: str, data: bytes, mime: str) -> None:
    base, key, bucket = _cfg()
    try:
        r = httpx.post(f"{base}/object/{bucket}/{path}", content=data, timeout=120,
                       headers=_headers(key, {"Content-Type": mime or "application/octet-stream", "x-upsert": "false"}))
    except httpx.HTTPError:
        raise TeamError(502, "File storage is unreachable")
    if r.status_code >= 400:
        raise TeamError(502, "Could not store the file")


def get(path: str) -> bytes:
    base, key, bucket = _cfg()
    try:
        r = httpx.get(f"{base}/object/{bucket}/{path}", timeout=120, headers=_headers(key))
    except httpx.HTTPError:
        raise TeamError(502, "File storage is unreachable")
    if r.status_code >= 400:
        raise TeamError(502, "Could not read the file")
    return r.content


def delete(path: str) -> None:
    base, key, bucket = _cfg()
    try:
        httpx.delete(f"{base}/object/{bucket}/{path}", timeout=30, headers=_headers(key))
    except httpx.HTTPError:
        pass
