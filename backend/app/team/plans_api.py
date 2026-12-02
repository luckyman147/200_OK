"""HTTP routes for shared plans and team notes (logic is in plans.py)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from . import plans
from .auth import current_user
from .db import Conn
from .service import TeamError

router = APIRouter(prefix="/team")


def _limit_body(request: Request) -> None:
    """Refuse an oversized plan before it is read (the limit plus room for the other fields)."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > plans.MAX_PLAN_BYTES + 10_000:
        raise TeamError(413, "The plan is too large to share")


class PublishIn(BaseModel):
    project_ref: str = Field(max_length=80)
    name: str = Field(max_length=120)
    version: int
    summary: str | None = Field(default=None, max_length=500)
    plan: dict


class NoteIn(BaseModel):
    path: str = Field(default="", max_length=200)
    text: str = Field(max_length=5000)


class EditIn(BaseModel):
    text: str = Field(max_length=5000)


class MarkIn(BaseModel):
    note_ids: list[str] = Field(max_length=200)


class SummaryIn(BaseModel):
    ids: list[str] = Field(max_length=200)


@router.post("/workspaces/{ws}/plans", dependencies=[Depends(_limit_body)])
def publish(ws: str, b: PublishIn, u=Depends(current_user), conn=Conn):
    return plans.publish(conn, u["id"], ws, b.project_ref, b.name, b.version, b.summary, b.plan)


@router.get("/workspaces/{ws}/plans")
def list_plans(ws: str, u=Depends(current_user), conn=Conn):
    return plans.list_plans(conn, u["id"], ws)


@router.post("/plans/summary")
def summaries(b: SummaryIn, u=Depends(current_user), conn=Conn):
    return plans.plan_summaries(conn, u["id"], b.ids)


@router.get("/plans/{plan_id}")
def get_plan(plan_id: str, u=Depends(current_user), conn=Conn):
    return plans.get_plan(conn, u["id"], plan_id)


@router.post("/plans/{plan_id}/notes")
def add_note(plan_id: str, b: NoteIn, u=Depends(current_user), conn=Conn):
    return plans.add_note(conn, u["id"], plan_id, b.path, b.text)


@router.get("/plans/{plan_id}/notes/unimported")
def unimported(plan_id: str, u=Depends(current_user), conn=Conn):
    return plans.unimported_notes(conn, u["id"], plan_id)


@router.post("/plans/{plan_id}/notes/mark-imported")
def mark_imported(plan_id: str, b: MarkIn, u=Depends(current_user), conn=Conn):
    return {"updated": plans.mark_imported(conn, u["id"], plan_id, b.note_ids)}


@router.post("/plans/{plan_id}/close")
def close(plan_id: str, u=Depends(current_user), conn=Conn):
    plans.close_plan(conn, u["id"], plan_id)
    return {"ok": True}


@router.patch("/notes/{note_id}")
def edit_note(note_id: str, b: EditIn, u=Depends(current_user), conn=Conn):
    return plans.edit_note(conn, u["id"], note_id, b.text)


@router.delete("/notes/{note_id}")
def delete_note(note_id: str, u=Depends(current_user), conn=Conn):
    plans.delete_note(conn, u["id"], note_id)
    return {"ok": True}
