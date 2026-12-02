"""Local backend -> hosted team server (Render). The LLM CLIs keep running here on the user's PC; this module is the
only thing that talks to the remote server. The desktop UI calls /remote/* on the local backend, so the
Supabase session never reaches the renderer: the refresh token lives in the OS keyring and the short-lived
access token stays in memory."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import threading
from typing import Optional

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel

from . import apiproviders, db, lifecycle, monitor, teamcache

router = APIRouter(prefix="/remote")
KEYRING_SERVICE, KEYRING_KEY = "council", "remote:session"
WAKE_TIMEOUT = 90  # seconds: the free hosting plan sleeps when idle and takes up to a minute to wake
DEVICE_KEY = "remote:device"
_access: dict = {"token": None}
_account: dict = {"id": None}  # whose data the app is showing right now (None = nobody signed in)
cache = teamcache.TeamCache()  # team data kept in this computer's memory (see teamcache.py)
_http_client: Optional[httpx.Client] = None
_http_lock = threading.Lock()
_refreshes: set = set()        # background refresh threads, so tests can wait for them


class RemoteError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


def base_url() -> str:
    url = os.environ.get("COUNCIL_REMOTE_URL", "").rstrip("/")
    if not url:
        raise RemoteError(503, "The team server URL is not configured")
    return url


def saved_user_id() -> Optional[str]:
    saved = _load()
    return ((saved or {}).get("user") or {}).get("id")


def startup() -> None:
    """Open the database of the account that is already signed in (or the shared one when nobody is)."""
    uid = None if os.environ.get("COUNCIL_NO_ACCOUNT") else saved_user_id()
    try:
        db.use_account(uid)
    except ValueError:
        uid = None
        db.use_account(None)
    _account["id"] = uid


def activate(user_id: Optional[str]) -> None:
    """Switch the app's data to this account. Refused while a step is running, because that step would keep
    writing to the database that was active when it started."""
    if _account["id"] == user_id:
        return
    if lifecycle.active_runs() > 0:
        raise RemoteError(409, "A step is still running. Wait for it to finish, then try again.")
    cache.invalidate(_account["id"])  # the account we are leaving keeps nothing in memory
    db.use_account(user_id)
    apiproviders.install()  # custom API providers are stored per account
    _account["id"] = user_id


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
    cache.clear()  # signing out leaves nothing in memory
    try:
        import keyring
        keyring.delete_password(KEYRING_SERVICE, KEYRING_KEY)
    except Exception:
        pass


def _http() -> httpx.Client:
    """The one HTTP client used for every call to the team server. Building a client costs about 1.4 s on Windows (it
    loads the certificate bundle), and doing that on every call made every read, heartbeat and poll slow; reusing one
    also keeps connections open, so the secure connection is not set up again each time."""
    global _http_client
    with _http_lock:
        if _http_client is None:
            _http_client = httpx.Client(timeout=WAKE_TIMEOUT, limits=httpx.Limits(max_keepalive_connections=4, keepalive_expiry=60))
        return _http_client


def _post(path: str, body: dict) -> httpx.Response:
    try:
        return _http().post(base_url() + path, json=body, timeout=WAKE_TIMEOUT)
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
    activate(d["user"]["id"])  # this account's sessions replace the previous account's on screen
    user = _adopt(d)
    try:
        register_device()
    except Exception:  # the person is signed in either way; the next heartbeat retries
        pass
    return {"user": user}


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


# Calls that change nothing a cached list shows, so they must not empty the cache (the heartbeat runs every 20 s).
def _changes_cached_data(method: str, path: str) -> bool:
    if method.upper() == "GET" or not path.startswith("/team/"):
        return False
    return not (path.endswith("/heartbeat") or path == "/team/devices" or path == "/team/plans/summary")


def request(method: str, path: str, *, json_body=None, params=None, content=None, content_type=None,
            headers: Optional[dict] = None) -> httpx.Response:
    """Call the team server as the signed-in user; refresh the access token once if it expired. A write also forgets
    this account's cached team data, before (so a refresh already running cannot store old data) and after (so nothing
    stored while the write ran survives it)."""
    if not _access["token"] and not _refresh():
        raise RemoteError(401, "Not signed in")
    writes = _changes_cached_data(method, path)
    if writes:
        cache.invalidate(_account["id"])
    try:
        for attempt in (0, 1):
            try:
                sent = {"Authorization": f"Bearer {_access['token']}", **(headers or {})}
                if content_type:
                    sent["Content-Type"] = content_type
                r = _http().request(method, base_url() + path, json=json_body, content=content, params=params,
                                    timeout=WAKE_TIMEOUT, headers=sent)
            except httpx.HTTPError:
                raise RemoteError(502, "Cannot reach the team server")
            if r.status_code == 401 and attempt == 0 and _refresh():
                continue
            return r
        return r
    finally:
        if writes:
            cache.invalidate(_account["id"])


# ---- reading team data through the cache --------------------------------------------------------------------

def _cacheable(path: str) -> bool:
    return path.startswith("/team/") and not path.endswith("/download") and path != "/team/people"


REFUSALS = (401, 403, 404, 410)  # the server says "not yours" or "gone": the old copy must not stay on screen


def _entry_from(r: httpx.Response) -> Optional[teamcache.Entry]:
    ctype = r.headers.get("content-type", "")
    if r.status_code != 200 or not ctype.startswith("application/json"):
        return None  # errors, files and other kinds of reply are never kept
    return teamcache.Entry(r.content, 200, ctype, r.headers.get("etag"), cache.now())


def _refresh_in_background(key: tuple, path: str, params: dict, etag: Optional[str], generation: int) -> None:
    if not cache.begin_refresh(key):
        return  # one refresh per entry at a time

    def run():
        try:
            r = request("GET", path, params=params, headers={"If-None-Match": etag} if etag else None)
            if r.status_code == 304:
                cache.touch(key, generation)
            elif r.status_code in REFUSALS:
                cache.drop(key, generation)  # access removed or item deleted: stop showing the old copy
            else:
                e = _entry_from(r)
                if e:
                    cache.store(key, e, generation)  # refused if a write or sign-out happened since we started
        except Exception:  # noqa: BLE001  (the stale entry stays: a failed refresh never replaces good data)
            pass
        finally:
            cache.end_refresh(key)
            _refreshes.discard(threading.current_thread())
    t = threading.Thread(target=run, daemon=True)
    _refreshes.add(t)
    t.start()


def wait_idle(timeout: float = 2.0) -> None:
    """Wait for background refreshes to finish (tests)."""
    for t in list(_refreshes):
        t.join(timeout)


def cached_get(path: str, params: dict, fresh: bool) -> tuple[bytes, int, str, str, Optional[str]]:
    """Read team data: (body, status, content type, X-Cache state, version).
    hit: from memory, no server call. stale: from memory at once, refreshed in the background.
    miss / fresh: the server is asked now (with the stored version, so an unchanged answer is a tiny 304)."""
    account = _account["id"]
    key = cache.key(account, path, params)
    generation = cache.generation(account)  # read before any server call: a write in between cancels what we store
    state, entry = cache.lookup(key)
    if not fresh and state == "hit":
        return entry.body, entry.status, entry.content_type, "hit", entry.etag
    if not fresh and state == "stale":
        _refresh_in_background(key, path, params, entry.etag, generation)
        return entry.body, entry.status, entry.content_type, "stale", entry.etag
    label = "fresh" if fresh else "miss"
    r = request("GET", path, params=params, headers={"If-None-Match": entry.etag} if entry and entry.etag else None)
    if r.status_code == 304 and entry:
        cache.touch(key, generation)
        return entry.body, entry.status, entry.content_type, label, entry.etag
    if r.status_code in REFUSALS and entry:
        cache.drop(key, generation)
    e = _entry_from(r)
    if e:
        cache.store(key, e, generation)
    return r.content, r.status_code, r.headers.get("content-type", "application/json"), label, r.headers.get("etag")


# ---- this installation as a "device": proves the person has the app, and shows them as online -----------------

def device_identity() -> dict:
    """A keypair created once per installation. The private half never leaves the system keyring."""
    import keyring
    raw = keyring.get_password(KEYRING_SERVICE, DEVICE_KEY)
    if raw:
        return json.loads(raw)
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import x25519
    priv = x25519.X25519PrivateKey.generate()
    pub = priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    ident = {
        "public_key": base64.b64encode(pub).decode(),
        "private_key": base64.b64encode(priv.private_bytes(
            serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())).decode(),
        "fingerprint": hashlib.sha256(pub).hexdigest()[:32],
    }
    keyring.set_password(KEYRING_SERVICE, DEVICE_KEY, json.dumps(ident))
    return ident


def register_device() -> None:
    ident = device_identity()
    r = request("POST", "/team/devices", json_body={
        "public_key": ident["public_key"], "fingerprint": ident["fingerprint"], "label": socket.gethostname()[:80]})
    if r.status_code >= 400:
        raise RemoteError(r.status_code, _detail(r))


def heartbeat() -> None:
    """Mark this device online and publish this PC's live LLM activity."""
    fp = device_identity()["fingerprint"]
    activity = {}
    try:
        activity = monitor.build_local_activity()
    except Exception:
        pass
    r = request("POST", f"/team/devices/{fp}/heartbeat", json_body={"activity": activity})
    if r.status_code == 404:
        register_device()
    elif r.status_code >= 400:
        raise RemoteError(r.status_code, _detail(r))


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
    try:
        activate(None)
    except RemoteError as e:
        raise HTTPException(e.status, e.detail)
    clear()
    return {"ok": True}


@router.post("/legacy/import")
def import_legacy():
    """One-off: copy the sessions saved before accounts existed into this (empty) account."""
    if _account["id"] is None:
        raise HTTPException(401, "Sign in first")
    try:
        return {"imported": db.import_legacy()}
    except ValueError as e:
        raise HTTPException(409, str(e))


@router.post("/heartbeat")
def beat():
    try:
        heartbeat()
    except RemoteError as e:
        raise HTTPException(e.status, e.detail)
    return {"ok": True}


@router.get("/status")
def status():
    saved = _load()
    try:
        url = base_url()
    except RemoteError:
        url = ""
    return {"configured": bool(url), "signed_in": bool(saved), "user": (saved or {}).get("user"),
            "legacy": db.legacy_info() if _account["id"] else {"available": False, "projects": 0}}


@router.api_route("/team/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def team(path: str, request_: Request):
    if ".." in path or path.startswith(("/", "\\")) or "@" in path or "?" in path:
        raise HTTPException(400, "Bad path")
    if request_.method == "GET" and _cacheable("/team/" + path):
        try:
            data, status, ctype, state, etag = await run_in_threadpool(
                cached_get, "/team/" + path, dict(request_.query_params), request_.headers.get("x-cache-mode") == "fresh")
        except RemoteError as e:
            raise HTTPException(e.status, e.detail)
        out = {"X-Cache": state, **({"X-Data-Version": etag} if etag else {})}
        return Response(data, status_code=status, media_type=ctype, headers=out)
    body, raw, ctype = None, None, None
    if request_.method in ("POST", "PATCH"):
        ctype = request_.headers.get("content-type", "")
        if ctype.startswith("application/json"):
            try:
                body = await request_.json()
            except Exception:
                body = None
        else:
            raw = await request_.body()  # a file upload: pass the bytes through untouched
    try:
        r = await run_in_threadpool(
            lambda: request(request_.method, "/team/" + path, json_body=body, params=dict(request_.query_params),
                            content=raw, content_type=ctype if raw is not None else None))
    except RemoteError as e:
        raise HTTPException(e.status, e.detail)
    if r.headers.get("content-type", "").startswith("application/json"):
        return JSONResponse(r.json(), status_code=r.status_code)
    if r.status_code < 400:  # a file download
        keep = {k: v for k, v in r.headers.items() if k.lower() in ("content-disposition", "x-content-type-options")}
        return Response(r.content, status_code=r.status_code, media_type=r.headers.get("content-type"), headers=keep)
    return JSONResponse({"detail": "Unexpected reply from the team server"}, status_code=502)
