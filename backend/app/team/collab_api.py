"""HTTP routes for shared project streams, modifier handoff, stage notes, diffs, and code archives."""
from __future__ import annotations
import base64
from typing import Optional
from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, Field
from . import storage, versioning
from .auth import current_user
from .db import Conn

router = APIRouter(prefix="/team")


class StreamIn(BaseModel):
    project_ref: str = Field(max_length=80)
    name: str = Field(max_length=120)
    snapshot: dict
    code_zip_b64: Optional[str] = None
    code_manifest: dict = {}


class RevisionIn(BaseModel):
    base_version: int
    stage: str = "new"
    summary: str = Field(default="", max_length=300)
    snapshot: dict
    code_zip_b64: Optional[str] = None
    code_manifest: dict = {}


class ModifierIn(BaseModel):
    modifier_user_id: str


class RoleIn(BaseModel):
    user_id: str
    role: str


class StageNoteIn(BaseModel):
    stage: str
    target_ref: str = Field(default="", max_length=120)
    text: str = Field(max_length=2000)


class ApplyNotesIn(BaseModel):
    note_ids: list[str]
    applied_version: int


@router.get("/workspaces/{ws}/streams")
def list_streams(ws: str, u=Depends(current_user), conn=Conn):
    return versioning.list_streams(conn, u["id"], ws)


@router.post("/workspaces/{ws}/streams")
def create_stream(ws: str, b: StreamIn, u=Depends(current_user), conn=Conn):
    raw = base64.b64decode(b.code_zip_b64) if b.code_zip_b64 else None
    return versioning.create_stream(conn, u["id"], ws, b.project_ref, b.name, b.snapshot, raw, b.code_manifest)


@router.get("/streams/{sid}")
def get_stream(sid: str, u=Depends(current_user), conn=Conn):
    return versioning.get_stream(conn, u["id"], sid)


@router.get("/streams/{sid}/revisions/{ver}")
def get_revision(sid: str, ver: int, u=Depends(current_user), conn=Conn):
    return versioning.get_revision(conn, u["id"], sid, ver)


@router.get("/streams/{sid}/revisions/{ver}/code")
def download_revision_code(sid: str, ver: int, u=Depends(current_user), conn=Conn):
    rev = versioning.get_revision(conn, u["id"], sid, ver)
    key = rev.get("code_storage_key")
    if not key:
        return Response(status_code=204)
    return Response(storage.get(key), media_type="application/zip")


@router.post("/streams/{sid}/revisions")
def commit_revision(sid: str, b: RevisionIn, u=Depends(current_user), conn=Conn):
    raw = base64.b64decode(b.code_zip_b64) if b.code_zip_b64 else None
    return versioning.commit_revision(conn, u["id"], sid, b.base_version, b.stage, b.summary, b.snapshot, raw, b.code_manifest)


@router.get("/streams/{sid}/diff")
def diff_revisions(sid: str, from_ver: int, to_ver: int, u=Depends(current_user), conn=Conn):
    a = versioning.get_revision(conn, u["id"], sid, from_ver)
    b = versioning.get_revision(conn, u["id"], sid, to_ver)
    return versioning.compute_diff(a, b)


@router.post("/streams/{sid}/rollback")
def rollback_revision(sid: str, target_version: int, u=Depends(current_user), conn=Conn):
    return versioning.rollback(conn, u["id"], sid, target_version)


@router.put("/streams/{sid}/modifier")
def set_modifier(sid: str, b: ModifierIn, u=Depends(current_user), conn=Conn):
    return versioning.set_modifier(conn, u["id"], sid, b.modifier_user_id)


@router.put("/streams/{sid}/roles")
def set_role(sid: str, b: RoleIn, u=Depends(current_user), conn=Conn):
    return versioning.set_role(conn, u["id"], sid, b.user_id, b.role)


@router.get("/streams/{sid}/notes")
def list_notes(sid: str, stage: Optional[str] = None, u=Depends(current_user), conn=Conn):
    return versioning.list_stage_notes(conn, u["id"], sid, stage)


@router.post("/streams/{sid}/notes")
def add_note(sid: str, b: StageNoteIn, u=Depends(current_user), conn=Conn):
    return versioning.add_stage_note(conn, u["id"], sid, b.stage, b.target_ref, b.text)


@router.post("/streams/{sid}/notes/apply")
def apply_notes(sid: str, b: ApplyNotesIn, u=Depends(current_user), conn=Conn):
    return {"updated": versioning.mark_notes_applied(conn, u["id"], sid, b.note_ids, b.applied_version)}
