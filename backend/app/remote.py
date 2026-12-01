"""Local backend -> hosted team server (Render). The LLM CLIs keep running here on the user's PC; this module is the
only thing that talks to the remote server. The desktop UI calls /remote/* on the local backend, so the
Supabase session never reaches the renderer: the refresh token lives in the OS keyring and the short-lived
access token stays in memory."""
from __future__ import annotations

import json
import os
from typing import Optional

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

router = APIRouter(prefix="/remote")
KEYRING_SERVICE, KEYRING_KEY = "council", "remote:session"
_access: dict = {"token": None}


class RemoteError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


def base_url() -> str:
    url = os.environ.get("COUNCIL_REMOTE_URL", "").rstrip("/")
    if not url:
        raise RemoteError(503, "The team server URL is not configured")
    return url


def _load() -> Optional[dict]:
    try:
        import keyring
        raw = keyring.get_password(KEYRING_SERVICE, KEYRING_KEY)
        return json.loads(raw) if raw else None
    except Exception:
        return None


def _save(refresh_token: str, user: dict) -> None:
    import keyring
    keyring.set_password(KEYRING_SERVICE, KEYRING_KEY, json.dumps({"refresh_token": refresh_token, "user": user}))


def clear() -> None:
    _access["token"] = None
    try:
        import keyring
        keyring.delete_password(KEYRING_SERVICE, KEYRING_KEY)
    except Exception:
        pass


def _post(path: str, body: dict) -> httpx.Response:
    try:
        return httpx.post(base_url() + path, json=body, timeout=20)
    except httpx.HTTPError:
        raise RemoteError(502, "Cannot reach the team server")


def _detail(r: httpx.Response) -> str:
    try:
        return str(r.json().get("detail", "Request failed"))
    except Exception:
        return "Request failed"


def _adopt(session: dict) -> dict:
    _access["token"] = session["access_token"]
    _save(session["refresh_token"], session["user"])
    return session["user"]


def sign_in(path: str, email: str, password: str) -> dict:
    r = _post(path, {"email": email, "password": password})
    if r.status_code >= 400:
        raise RemoteError(r.status_code, _detail(r))
    d = r.json()
    if d.get("confirm_email"):
        return {"confirm_email": True, "user": d.get("user")}
    return {"user": _adopt(d)}


def _refresh() -> bool:
    saved = _load()
    if not saved:
        return False
    r = _post("/auth/refresh", {"refresh_token": saved["refresh_token"]})
    if r.status_code >= 400:
        clear()
        return False
    _adopt(r.json())
    return True


def request(method: str, path: str, *, json_body=None, params=None, content=None, content_type=None) -> httpx.Response:
    """Call the team server as the signed-in user; refresh the access token once if it expired."""
    if not _access["token"] and not _refresh():
        raise RemoteError(401, "Not signed in")
    for attempt in (0, 1):
        try:
            headers = {"Authorization": f"Bearer {_access['token']}"}
            if content_type:
                headers["Content-Type"] = content_type
            r = httpx.request(method, base_url() + path, json=json_body, content=content, params=params,
                              timeout=120 if content is not None or method == "GET" else 30, headers=headers)
        except httpx.HTTPError:
            raise RemoteError(502, "Cannot reach the team server")
        if r.status_code == 401 and attempt == 0 and _refresh():
            continue
        return r
    return r


# ---- routes (protected by the local backend's own token middleware) ---------------------------------

class Creds(BaseModel):
    email: str
    password: str


def _wrap(fn):
    try:
        return fn()
    except RemoteError as e:
        raise HTTPException(e.status, e.detail)


@router.post("/login")
def login(b: Creds):
    return _wrap(lambda: sign_in("/auth/login", b.email, b.password))


@router.post("/signup")
def signup(b: Creds):
    return _wrap(lambda: sign_in("/auth/signup", b.email, b.password))


@router.post("/logout")
def logout():
    clear()
    return {"ok": True}


@router.get("/status")
def status():
    saved = _load()
    try:
        url = base_url()
    except RemoteError:
        url = ""
    return {"configured": bool(url), "signed_in": bool(saved), "user": (saved or {}).get("user")}


@router.api_route("/team/{path:path}", methods=["GET", "POST", "DELETE"])
async def team(path: str, request_: Request):
    if ".." in path or path.startswith(("/", "\\")) or "@" in path or "?" in path:
        raise HTTPException(400, "Bad path")
    body, raw, ctype = None, None, None
    if request_.method == "POST":
        ctype = request_.headers.get("content-type", "")
        if ctype.startswith("application/json"):
            try:
                body = await request_.json()
            except Exception:
                body = None
        else:
            raw = await request_.body()  # a file upload: pass the bytes through untouched
    try:
        r = request(request_.method, "/team/" + path, json_body=body, params=dict(request_.query_params),
                    content=raw, content_type=ctype if raw is not None else None)
    except RemoteError as e:
        raise HTTPException(e.status, e.detail)
    if r.headers.get("content-type", "").startswith("application/json"):
        return JSONResponse(r.json(), status_code=r.status_code)
    if r.status_code < 400:  # a file download
        keep = {k: v for k, v in r.headers.items() if k.lower() in ("content-disposition", "x-content-type-options")}
        return Response(r.content, status_code=r.status_code, media_type=r.headers.get("content-type"), headers=keep)
    return JSONResponse({"detail": "Unexpected reply from the team server"}, status_code=502)
