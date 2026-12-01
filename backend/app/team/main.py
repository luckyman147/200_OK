"""Hosted team API. Run: uvicorn app.team.main:app"""
from __future__ import annotations

from typing import Literal

import psycopg.errors
from fastapi import APIRouter, Depends, FastAPI, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

import uuid
from urllib.parse import quote

from . import accounts, service, storage
from .auth import current_user
from .db import get_conn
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
def register_device(b: DeviceIn, u=Depends(current_user), conn=Depends(get_conn)):
    return service.register_device(conn, u["id"], b.public_key, b.fingerprint, b.label)


@router.post("/devices/{fingerprint}/heartbeat")
def heartbeat(fingerprint: str, u=Depends(current_user), conn=Depends(get_conn)):
    service.heartbeat(conn, u["id"], fingerprint)
    return {"ok": True}


@router.get("/people")
def people(q: str, u=Depends(current_user), conn=Depends(get_conn)):
    return service.search_people(conn, u["id"], q)


@router.post("/workspaces")
def create_workspace(b: WorkspaceIn, u=Depends(current_user), conn=Depends(get_conn)):
    return service.create_workspace(conn, u["id"], b.name)


@router.get("/workspaces")
def workspaces(u=Depends(current_user), conn=Depends(get_conn)):
    return service.my_workspaces(conn, u["id"])


@router.get("/workspaces/{ws}/members")
def members(ws: str, u=Depends(current_user), conn=Depends(get_conn)):
    return service.members(conn, u["id"], ws)


@router.delete("/workspaces/{ws}/members/{user_id}")
def remove_member(ws: str, user_id: str, u=Depends(current_user), conn=Depends(get_conn)):
    service.remove_member(conn, u["id"], ws, user_id)
    return {"ok": True}


@router.post("/workspaces/{ws}/invites")
def create_invite(ws: str, b: InviteIn, u=Depends(current_user), conn=Depends(get_conn)):
    return service.create_invite(conn, u["id"], ws, b.invitee_user_id, b.role)


@router.delete("/workspaces/{ws}/invites/{invite_id}")
def revoke_invite(ws: str, invite_id: str, u=Depends(current_user), conn=Depends(get_conn)):
    service.revoke_invite(conn, u["id"], ws, invite_id)
    return {"ok": True}


@router.get("/invites")
def my_invites(u=Depends(current_user), conn=Depends(get_conn)):
    return service.my_invites(conn, u["id"])


@router.post("/invites/{invite_id}/respond")
def respond(invite_id: str, b: RespondIn, u=Depends(current_user), conn=Depends(get_conn)):
    return service.respond_to_invite(conn, u["id"], invite_id, b.accept)


class ShareIn(BaseModel):
    to_user_ids: list[str] = Field(max_length=service.MAX_RECIPIENTS)
    message: str | None = Field(default=None, max_length=300)


@router.post("/workspaces/{ws}/files")
async def upload_file(ws: str, name: str, request: Request, u=Depends(current_user), conn=Depends(get_conn)):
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
    rec = await run_in_threadpool(service.create_file, conn, u["id"], ws, name, len(data), mime, path)  # checks access first
    try:
        await run_in_threadpool(storage.put, path, data, mime)
    except Exception:
        conn.rollback()
        raise
    return rec


@router.get("/workspaces/{ws}/files")
def list_files(ws: str, u=Depends(current_user), conn=Depends(get_conn)):
    return service.list_files(conn, u["id"], ws)


@router.post("/files/{file_id}/share")
def share_file(file_id: str, b: ShareIn, u=Depends(current_user), conn=Depends(get_conn)):
    return service.share_file(conn, u["id"], file_id, b.to_user_ids, b.message)


@router.get("/files/{file_id}/download")
def download(file_id: str, u=Depends(current_user), conn=Depends(get_conn)):
    f = service.file_for_download(conn, u["id"], file_id)
    data = storage.get(f["path"])
    return Response(data, media_type=f["mime"] or "application/octet-stream", headers={
        "Content-Disposition": "attachment; filename*=UTF-8''" + quote(f["name"]), "X-Content-Type-Options": "nosniff"})


@router.get("/notifications")
def notifications(unread: bool = False, u=Depends(current_user), conn=Depends(get_conn)):
    return service.list_notifications(conn, u["id"], unread)


@router.post("/notifications/read-all")
def read_all(u=Depends(current_user), conn=Depends(get_conn)):
    return {"updated": service.mark_read(conn, u["id"], None)}


@router.post("/notifications/{nid}/read")
def read_one(nid: str, u=Depends(current_user), conn=Depends(get_conn)):
    return {"updated": service.mark_read(conn, u["id"], nid)}


app = FastAPI(title="Team API")
app.add_middleware(CORSMiddleware, allow_origins=["http://localhost:5173", "http://127.0.0.1:5173", "null", "file://"],
                   allow_methods=["*"], allow_headers=["*"])
app.include_router(router)
app.include_router(accounts.router)


@app.exception_handler(TeamError)
def team_error(_req, e: TeamError):
    return JSONResponse({"detail": e.message}, status_code=e.status)


@app.exception_handler(psycopg.errors.InvalidTextRepresentation)
def bad_id(_req, _e):  # a path id that is not a UUID
    return JSONResponse({"detail": "Invalid id"}, status_code=422)


@app.get("/health")
def health():
    return {"ok": True}
