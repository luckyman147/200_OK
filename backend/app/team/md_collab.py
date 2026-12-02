"""Low-volume shared Markdown plan collaboration with signed, dated modification ledger."""
from __future__ import annotations
import uuid
from .. import plan_md
from .service import TeamError, _email, notify, require_member

_DDL = """
CREATE TABLE IF NOT EXISTS shared_md_docs (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    project_ref text NOT NULL,
    title text NOT NULL,
    current_version int NOT NULL DEFAULT 1,
    content_md text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS shared_md_revisions (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    doc_id uuid NOT NULL REFERENCES shared_md_docs(id) ON DELETE CASCADE,
    version int NOT NULL,
    author_id uuid NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    author_email text NOT NULL,
    agent_name text NOT NULL DEFAULT 'agent',
    summary text NOT NULL DEFAULT '',
    diff_text text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT now()
);
"""


def ensure_schema(conn) -> None:
    conn.execute(_DDL)


def _require_editor(conn, uid: str, ws: str) -> str:
    role = require_member(conn, uid, ws)
    if role == "guest":
        raise TeamError(403, "Guests have read-only access and cannot edit the shared Markdown plan")
    return role


def _load_doc(conn, did: str) -> dict | None:
    r = conn.execute("SELECT * FROM shared_md_docs WHERE id=%s", (did,)).fetchone()
    if not r:
        return None
    revs = conn.execute("SELECT version,author_email,agent_name,summary,diff_text,created_at FROM shared_md_revisions WHERE doc_id=%s ORDER BY version DESC", (did,)).fetchall()
    return {
        "id": str(r["id"]), "workspace_id": str(r["workspace_id"]), "project_ref": r["project_ref"],
        "title": r["title"], "current_version": r["current_version"], "content_md": r["content_md"],
        "updated_at": r["updated_at"].isoformat() if r["updated_at"] else None,
        "revisions": [{"version": x["version"], "author": x["author_email"], "agent_name": x["agent_name"],
                       "summary": x["summary"], "diff_text": x["diff_text"],
                       "created_at": x["created_at"].isoformat() if x["created_at"] else None} for x in revs],
    }


def _store_doc(conn, doc: dict) -> None:
    conn.execute(
        "INSERT INTO shared_md_docs(id,workspace_id,project_ref,title,current_version,content_md) VALUES(%s,%s,%s,%s,%s,%s) "
        "ON CONFLICT (id) DO UPDATE SET title=EXCLUDED.title,current_version=EXCLUDED.current_version,content_md=EXCLUDED.content_md,updated_at=now()",
        (doc["id"], doc["workspace_id"], doc["project_ref"], doc["title"], doc["current_version"], doc["content_md"]),
    )


def _store_rev(conn, rev: dict) -> None:
    conn.execute(
        "INSERT INTO shared_md_revisions(doc_id,version,author_id,author_email,agent_name,summary,diff_text) VALUES(%s,%s,%s,%s,%s,%s,%s)",
        (rev["doc_id"], rev["version"], rev["author_id"], rev["author_email"], rev["agent_name"], rev["summary"], rev["diff_text"]),
    )


def _notify_others(conn, ws: str, uid: str, doc_id: str, title: str, msg: str) -> None:
    for m in conn.execute("SELECT user_id FROM memberships WHERE workspace_id=%s AND user_id<>%s", (ws, uid)).fetchall():
        notify(conn, m["user_id"], "plan_shared", "md_doc", doc_id, ws, title, msg)


def create_doc(conn, uid: str, ws: str, project_ref: str, title: str, content_md: str, agent_name: str = "agent") -> dict:
    ensure_schema(conn)
    _require_editor(conn, uid, ws)
    who, did = _email(conn, uid), str(uuid.uuid4())
    signed = plan_md.append_signature(content_md, 1, who, agent_name, "Initial shared plan")
    doc = {"id": did, "workspace_id": ws, "project_ref": project_ref, "title": title[:120] or "PROJECT_PLAN.md",
           "current_version": 1, "content_md": signed}
    _store_doc(conn, doc)
    _store_rev(conn, {"doc_id": did, "version": 1, "author_id": uid, "author_email": who,
                      "agent_name": agent_name[:30], "summary": "Initial shared plan", "diff_text": plan_md.compact_diff("", signed)})
    _notify_others(conn, ws, uid, did, f"{who} shared PROJECT_PLAN.md: {doc['title']}", f"Agent: {agent_name}")
    return _load_doc(conn, did) or doc


def list_docs(conn, uid: str, ws: str) -> list[dict]:
    ensure_schema(conn)
    require_member(conn, uid, ws)
    rows = conn.execute(
        "SELECT d.id,d.project_ref,d.title,d.current_version,d.updated_at,"
        "(SELECT author_email || ' (' || agent_name || ')' FROM shared_md_revisions r WHERE r.doc_id=d.id ORDER BY r.version DESC LIMIT 1) AS last_editor "
        "FROM shared_md_docs d WHERE d.workspace_id=%s ORDER BY d.updated_at DESC", (ws,),
    ).fetchall()
    return [{"id": str(r["id"]), "project_ref": r["project_ref"], "title": r["title"],
             "current_version": r["current_version"], "last_editor": r["last_editor"] or "",
             "updated_at": r["updated_at"].isoformat() if r["updated_at"] else None} for r in rows]


def get_doc(conn, uid: str, doc_id: str) -> dict:
    ensure_schema(conn)
    doc = _load_doc(conn, doc_id)
    if not doc:
        raise TeamError(404, "Shared Markdown plan not found")
    role = require_member(conn, uid, doc["workspace_id"])
    return {**doc, "can_edit": role != "guest"}


def commit_revision(conn, uid: str, doc_id: str, base_version: int, content_md: str, agent_name: str, summary: str) -> dict:
    ensure_schema(conn)
    doc = _load_doc(conn, doc_id)
    if not doc:
        raise TeamError(404, "Shared Markdown plan not found")
    _require_editor(conn, uid, doc["workspace_id"])
    if base_version != doc["current_version"]:
        raise TeamError(409, f"Stale version v{base_version}; latest is v{doc['current_version']}. Pull before committing.")
    who, nv = _email(conn, uid), doc["current_version"] + 1
    signed = plan_md.append_signature(content_md, nv, who, agent_name, summary)
    diff_text = plan_md.compact_diff(doc["content_md"], signed)
    _store_doc(conn, {**doc, "current_version": nv, "content_md": signed})
    _store_rev(conn, {"doc_id": doc_id, "version": nv, "author_id": uid, "author_email": who,
                      "agent_name": agent_name[:30], "summary": summary[:200], "diff_text": diff_text})
    _notify_others(conn, doc["workspace_id"], uid, doc_id, f"{who} ({agent_name}) updated {doc['title']} to v{nv}", summary[:160])
    return _load_doc(conn, doc_id) or {**doc, "current_version": nv, "content_md": signed}
