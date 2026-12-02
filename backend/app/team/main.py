"""Hosted team API. Run: uvicorn app.team.main:app"""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Literal

import psycopg.errors
from fastapi import APIRouter, Depends, FastAPI, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

import uuid
from urllib.parse import quote

from . import accounts, db, hackathon, http_cache, service, storage
from .collab_api import router as collab_router
from .md_api import router as md_router
from .plans_api import router as plans_router
from .auth import current_user
from .db import Conn, conn_source
from .service import TeamError

router = APIRouter(prefix="/team")


class DeviceIn(BaseModel):
    public_key: str
    fingerprint: str
    label: str | None = None


class WorkspaceIn(BaseModel):
    name: str = Field(max_length=80)


class InviteIn(BaseModel):
    invitee_user_id: str
    role: Literal["admin", "member", "guest"] = "member"


class RespondIn(BaseModel):
    accept: bool


@router.post("/devices")
def register_device(b: DeviceIn, u=Depends(current_user), conn=Conn):
    return service.register_device(conn, u["id"], b.public_key, b.fingerprint, b.label)


@router.post("/devices/{fingerprint}/heartbeat")
def heartbeat(fingerprint: str, b: dict | None = None, u=Depends(current_user), conn=Conn):
    service.heartbeat(conn, u["id"], fingerprint)
    if isinstance(b, dict) and isinstance(b.get("activity"), dict):
        hackathon.upsert_activity(conn, u["id"], fingerprint, b["activity"])
    return {"ok": True}


@router.get("/people")
def people(q: str, u=Depends(current_user), conn=Conn):
    return service.search_people(conn, u["id"], q)


@router.post("/workspaces")
def create_workspace(b: WorkspaceIn, u=Depends(current_user), conn=Conn):
    return service.create_workspace(conn, u["id"], b.name)


@router.get("/workspaces")
def workspaces(u=Depends(current_user), conn=Conn):
    return service.my_workspaces(conn, u["id"])


@router.get("/workspaces/{ws}/members")
def members(ws: str, u=Depends(current_user), conn=Conn):
    return service.members(conn, u["id"], ws)


@router.get("/workspaces/{ws}/activity")
def workspace_activity(ws: str, u=Depends(current_user), conn=Conn):
    return hackathon.workspace_activity(conn, u["id"], ws)


@router.get("/workspaces/{ws}/hackathon")
def get_hackathon(ws: str, u=Depends(current_user), conn=Conn):
    return hackathon.get_hackathon(conn, u["id"], ws)


@router.put("/workspaces/{ws}/hackathon")
def put_hackathon(ws: str, b: dict, u=Depends(current_user), conn=Conn):
    return hackathon.set_hackathon(conn, u["id"], ws, b)


@router.delete("/workspaces/{ws}/members/{user_id}")
def remove_member(ws: str, user_id: str, u=Depends(current_user), conn=Conn):
    service.remove_member(conn, u["id"], ws, user_id)
    return {"ok": True}


@router.post("/workspaces/{ws}/invites")
def create_invite(ws: str, b: InviteIn, u=Depends(current_user), conn=Conn):
    return service.create_invite(conn, u["id"], ws, b.invitee_user_id, b.role)


@router.delete("/workspaces/{ws}/invites/{invite_id}")
def revoke_invite(ws: str, invite_id: str, u=Depends(current_user), conn=Conn):
    service.revoke_invite(conn, u["id"], ws, invite_id)
    return {"ok": True}


@router.get("/invites")
def my_invites(u=Depends(current_user), conn=Conn):
    return service.my_invites(conn, u["id"])


@router.post("/invites/{invite_id}/respond")
def respond(invite_id: str, b: RespondIn, u=Depends(current_user), conn=Conn):
    return service.respond_to_invite(conn, u["id"], invite_id, b.accept)


class ShareIn(BaseModel):
    to_user_ids: list[str] = Field(max_length=service.MAX_RECIPIENTS)
    message: str | None = Field(default=None, max_length=300)


@router.post("/workspaces/{ws}/files")
async def upload_file(ws: str, name: str, request: Request, u=Depends(current_user), source=Depends(conn_source)):
    """Raw request body = the file bytes (name in the query). Capped at MAX_FILE_BYTES."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > service.MAX_FILE_BYTES:
        raise service.TeamError(413, "File is too large (25 MB maximum)")
    chunks, total = [], 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > service.MAX_FILE_BYTES:
            raise service.TeamError(413, "File is too large (25 MB maximum)")
        chunks.append(chunk)
    data = b"".join(chunks)
    if not data:
        raise service.TeamError(422, "The file is empty")
    mime = request.headers.get("content-type", "application/octet-stream")
    path = f"{ws}/{uuid.uuid4()}"

    def save():
        # One short transaction, taken only now that every byte has arrived (a slow client never holds a connection):
        # the record is kept only if the file reached storage, because any error here rolls it back.
        with source() as conn:
            rec = service.create_file(conn, u["id"], ws, name, len(data), mime, path)  # checks access first
            storage.put(path, data, mime)
            return rec
    return await run_in_threadpool(save)


@router.get("/workspaces/{ws}/files")
def list_files(ws: str, u=Depends(current_user), conn=Conn):
    return service.list_files(conn, u["id"], ws)


@router.post("/files/{file_id}/share")
def share_file(file_id: str, b: ShareIn, u=Depends(current_user), conn=Conn):
    return service.share_file(conn, u["id"], file_id, b.to_user_ids, b.message)


@router.get("/files/{file_id}/download")
def download(file_id: str, u=Depends(current_user), source=Depends(conn_source)):
    with source() as conn:  # the connection goes back before the file is fetched: storage can be slow
        f = service.file_for_download(conn, u["id"], file_id)
    data = storage.get(f["path"])
    return Response(data, media_type=f["mime"] or "application/octet-stream", headers={
        "Content-Disposition": "attachment; filename*=UTF-8''" + quote(f["name"]), "X-Content-Type-Options": "nosniff"})


@router.get("/notifications")
def notifications(unread: bool = False, u=Depends(current_user), conn=Conn):
    return service.list_notifications(conn, u["id"], unread)


@router.post("/notifications/read-all")
def read_all(u=Depends(current_user), conn=Conn):
    return {"updated": service.mark_read(conn, u["id"], None)}


@router.post("/notifications/{nid}/read")
def read_one(nid: str, u=Depends(current_user), conn=Conn):
    return {"updated": service.mark_read(conn, u["id"], nid)}


@asynccontextmanager
async def lifespan(_app: FastAPI):
    try:
        db.pool()  # open the pool at start so the first request does not pay for creating it
    except RuntimeError:
        pass  # DATABASE_URL is not set: the app still starts (and answers /health)
    yield
    db.close_pool()


app = FastAPI(title="Team API", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["http://localhost:5173", "http://127.0.0.1:5173", "null", "file://"],
                   allow_methods=["*"], allow_headers=["*"])
app.include_router(router)
app.include_router(accounts.router)
app.include_router(plans_router)
app.include_router(collab_router)
app.include_router(md_router)
http_cache.install(app)


@app.exception_handler(TeamError)
def team_error(_req, e: TeamError):
    return JSONResponse({"detail": e.message}, status_code=e.status)


@app.exception_handler(psycopg.errors.InvalidTextRepresentation)
def bad_id(_req, _e):  # a path id that is not a UUID
    return JSONResponse({"detail": "Invalid id"}, status_code=422)


@app.get("/health")
def health():
    return {"ok": True}
