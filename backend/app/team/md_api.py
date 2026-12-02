"""HTTP routes for shared project Markdown plans (signed, dated, low-volume diff revisions)."""
from __future__ import annotations
from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from . import md_collab
from .auth import current_user
from .db import Conn

router = APIRouter(prefix="/team")


class MdCreateIn(BaseModel):
    project_ref: str = Field(max_length=80)
    title: str = Field(max_length=120)
    content_md: str = Field(max_length=500_000)
    agent_name: str = Field(default="agent", max_length=40)


class MdRevIn(BaseModel):
    base_version: int
    content_md: str = Field(max_length=500_000)
    agent_name: str = Field(default="agent", max_length=40)
    summary: str = Field(default="Updated plan", max_length=200)


@router.get("/workspaces/{ws}/md")
def list_md(ws: str, u=Depends(current_user), conn=Conn):
    return md_collab.list_docs(conn, u["id"], ws)


@router.post("/workspaces/{ws}/md")
def create_md(ws: str, b: MdCreateIn, u=Depends(current_user), conn=Conn):
    return md_collab.create_doc(conn, u["id"], ws, b.project_ref, b.title, b.content_md, b.agent_name)


@router.get("/md/{doc_id}")
def get_md(doc_id: str, u=Depends(current_user), conn=Conn):
    return md_collab.get_doc(conn, u["id"], doc_id)


@router.post("/md/{doc_id}/revisions")
def push_md(doc_id: str, b: MdRevIn, u=Depends(current_user), conn=Conn):
    return md_collab.commit_revision(conn, u["id"], doc_id, b.base_version, b.content_md, b.agent_name, b.summary)
