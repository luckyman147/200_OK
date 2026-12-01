"""Sign-up / login through OUR backend, so the desktop never talks to Supabase (it only knows the Render URL).
The backend calls Supabase Auth with the publishable key and hands the session back."""
from __future__ import annotations

import os
import threading
import time
from collections import defaultdict, deque

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from .env import load_env

router = APIRouter(prefix="/auth")

_hits: dict[str, deque] = defaultdict(deque)
_lock = threading.Lock()
LIMIT, WINDOW = 10, 60.0  # attempts per IP per minute (single Render instance; use Redis if you scale out)


def _throttle(request: Request) -> None:
    ip = request.client.host if request.client else "?"
    now = time.monotonic()
    with _lock:
        q = _hits[ip]
        while q and now - q[0] > WINDOW:
            q.popleft()
        if len(q) >= LIMIT:
            raise HTTPException(429, "Too many attempts, try again in a minute")
        q.append(now)


class Credentials(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(min_length=8, max_length=128)


class Refresh(BaseModel):
    refresh_token: str = Field(max_length=2048)


def _call(path: str, body: dict, params: dict | None = None) -> httpx.Response:
    load_env()
    url, key = os.environ.get("SUPABASE_URL"), os.environ.get("SUPABASE_PUBLISHABLE_KEY")
    if not url or not key:
        raise HTTPException(503, "Auth is not configured on the server")
    try:
        return httpx.post(url.rstrip("/") + "/auth/v1" + path, json=body, params=params,
                          headers={"apikey": key}, timeout=15)
    except httpx.HTTPError:
        raise HTTPException(502, "Auth service unreachable")


def _session(r: httpx.Response) -> dict:
    d = r.json()
    u = d.get("user") or (d if "id" in d else {})  # with "Confirm email" on, signup returns the bare user
    return {"access_token": d.get("access_token"), "refresh_token": d.get("refresh_token"),
            "expires_in": d.get("expires_in"), "user": {"id": u.get("id"), "email": u.get("email")}}


@router.post("/signup")
def signup(b: Credentials, request: Request):
    _throttle(request)
    r = _call("/signup", b.model_dump())
    if r.status_code >= 400:
        raise HTTPException(400, "Could not create the account")  # do not reveal whether the email exists
    s = _session(r)
    if not s["access_token"]:  # Supabase has "Confirm email" turned on
        return {"confirm_email": True, "user": s["user"]}
    return s


@router.post("/login")
def login(b: Credentials, request: Request):
    _throttle(request)
    r = _call("/token", b.model_dump(), {"grant_type": "password"})
    if r.status_code >= 400:
        raise HTTPException(401, "Wrong email or password")
    return _session(r)


@router.post("/refresh")
def refresh(b: Refresh, request: Request):
    _throttle(request)
    r = _call("/token", b.model_dump(), {"grant_type": "refresh_token"})
    if r.status_code >= 400:
        raise HTTPException(401, "Session expired, log in again")
    return _session(r)
