"""Shared project streams: single-modifier governance, stage notes, and full state+code versioning."""
from __future__ import annotations
import json, uuid
from typing import Optional
from psycopg.types.json import Jsonb
from . import storage
from .diff import compute_diff  # noqa: F401
from .service import TeamError, _email, notify, require_member, role_of

PROJECT_ROLES = ("lead", "frontend", "backend", "ai_data", "design", "qa")
STAGES = ("research", "council", "plan")


def ensure_tables(conn) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS project_streams (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(), workspace_id uuid NOT NULL,
        project_ref text NOT NULL, owner_id uuid NOT NULL, modifier_user_id uuid NOT NULL,
        name text NOT NULL, head_version integer NOT NULL DEFAULT 1, status text NOT NULL DEFAULT 'new',
        updated_at timestamptz NOT NULL DEFAULT now())""")
    conn.execute("""CREATE TABLE IF NOT EXISTS project_revisions (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(), stream_id uuid NOT NULL,
        version integer NOT NULL, author_id uuid NOT NULL, author_role text NOT NULL DEFAULT 'lead',
        stage text NOT NULL DEFAULT 'new', summary text NOT NULL DEFAULT '',
        snapshot_json jsonb NOT NULL DEFAULT '{}'::jsonb, code_storage_key text,
        code_manifest jsonb NOT NULL DEFAULT '{}'::jsonb, created_at timestamptz NOT NULL DEFAULT now())""")
    conn.execute("""CREATE TABLE IF NOT EXISTS stage_notes (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(), stream_id uuid NOT NULL,
        stage text NOT NULL, target_ref text NOT NULL DEFAULT '', author_id uuid NOT NULL,
        author_role text NOT NULL DEFAULT '', text text NOT NULL, status text NOT NULL DEFAULT 'open',
        applied_version integer, created_at timestamptz NOT NULL DEFAULT now())""")
    conn.execute("""CREATE TABLE IF NOT EXISTS project_roles (
        stream_id uuid NOT NULL, user_id uuid NOT NULL, role text NOT NULL,
        PRIMARY KEY (stream_id, user_id))""")


def _stream(conn, uid: str, sid: str) -> dict:
    ensure_tables(conn)
    row = conn.execute("SELECT * FROM project_streams WHERE id=%s", (sid,)).fetchone()
    if not row or role_of(conn, uid, str(row["workspace_id"])) is None:
        raise TeamError(404, "Shared project not found")
    return row


def _user_role(conn, sid: str, uid: str) -> str:
    r = conn.execute("SELECT role FROM project_roles WHERE stream_id=%s AND user_id=%s", (sid, uid)).fetchone()
    return r["role"] if r else "member"


def _store_code(ws: str, sid: str, ver: int, code_zip: Optional[bytes]) -> Optional[str]:
    if not code_zip:
        return None
    key = f"{ws}/streams/{sid}/v{ver}.zip"
    storage.put(key, code_zip, "application/zip")
    return key


def create_stream(conn, uid: str, ws: str, ref: str, name: str, snapshot: dict,
                  code_zip: Optional[bytes] = None, manifest: Optional[dict] = None) -> dict:
    if require_member(conn, uid, ws) == "guest":
        raise TeamError(403, "Guests cannot share projects")
    ensure_tables(conn)
    sid = str(uuid.uuid4())
    conn.execute("INSERT INTO project_streams(id,workspace_id,project_ref,owner_id,modifier_user_id,name,head_version,status) VALUES(%s,%s,%s,%s,%s,%s,1,%s)",
                 (sid, ws, ref, uid, uid, (name or "Shared Project")[:120], snapshot.get("status", "new")))
    conn.execute("INSERT INTO project_roles(stream_id,user_id,role) VALUES(%s,%s,'lead')", (sid, uid))
    key = _store_code(ws, sid, 1, code_zip)
    conn.execute("INSERT INTO project_revisions(stream_id,version,author_id,author_role,stage,summary,snapshot_json,code_storage_key,code_manifest) VALUES(%s,1,%s,'lead',%s,%s,%s,%s,%s)",
                 (sid, uid, snapshot.get("status", "new"), "Initial version", Jsonb(snapshot), key, Jsonb(manifest or {})))
    return get_stream(conn, uid, sid)


def get_stream(conn, uid: str, sid: str) -> dict:
    st = _stream(conn, uid, sid)
    roles = {str(r["user_id"]): r["role"] for r in conn.execute("SELECT user_id,role FROM project_roles WHERE stream_id=%s", (sid,)).fetchall()}
    revs = conn.execute("SELECT r.version,r.author_id,u.email AS author,r.author_role,r.stage,r.summary,r.code_storage_key,r.code_manifest,r.created_at "
                        "FROM project_revisions r JOIN auth.users u ON u.id=r.author_id WHERE r.stream_id=%s ORDER BY r.version DESC", (sid,)).fetchall()
    return {"id": str(st["id"]), "workspace_id": str(st["workspace_id"]), "project_ref": st["project_ref"],
            "owner_id": str(st["owner_id"]), "modifier_user_id": str(st["modifier_user_id"]), "name": st["name"],
            "head_version": st["head_version"], "status": st["status"], "roles": roles,
            "revisions": [{"version": r["version"], "author_id": str(r["author_id"]), "author": r["author"],
                           "author_role": r["author_role"], "stage": r["stage"], "summary": r["summary"],
                           "has_code": bool(r["code_storage_key"]), "code_manifest": r["code_manifest"] or {},
                           "created_at": r["created_at"].isoformat()} for r in revs],
            "notes": list_stage_notes(conn, uid, sid)}


def list_streams(conn, uid: str, ws: str) -> list[dict]:
    require_member(conn, uid, ws)
    ensure_tables(conn)
    rows = conn.execute("SELECT s.*, u.email AS modifier_email FROM project_streams s JOIN auth.users u ON u.id=s.modifier_user_id "
                        "WHERE s.workspace_id=%s ORDER BY s.updated_at DESC", (ws,)).fetchall()
    return [{"id": str(r["id"]), "name": r["name"], "head_version": r["head_version"], "status": r["status"],
             "owner_id": str(r["owner_id"]), "modifier_user_id": str(r["modifier_user_id"]),
             "modifier_email": r["modifier_email"], "updated_at": r["updated_at"].isoformat()} for r in rows]


def set_modifier(conn, uid: str, sid: str, target_uid: str) -> dict:
    st = _stream(conn, uid, sid)
    wrole = role_of(conn, uid, str(st["workspace_id"]))
    if uid != str(st["owner_id"]) and wrole not in ("owner", "admin"):
        raise TeamError(403, "Only the project owner or workspace admin can set the modifier")
    require_member(conn, target_uid, str(st["workspace_id"]))
    conn.execute("UPDATE project_streams SET modifier_user_id=%s, updated_at=now() WHERE id=%s", (target_uid, sid))
    if target_uid != uid:
        notify(conn, target_uid, "plan_shared", "plan", sid, str(st["workspace_id"]),
               f"{_email(conn, uid)} set you as Modifier on {st['name']}", f"Synced at v{st['head_version']}")
    return get_stream(conn, uid, sid)


def set_role(conn, uid: str, sid: str, target_uid: str, role: str) -> dict:
    st = _stream(conn, uid, sid)
    if uid != str(st["owner_id"]) and role_of(conn, uid, str(st["workspace_id"])) not in ("owner", "admin"):
        raise TeamError(403, "Admins or project owner only")
    if role not in PROJECT_ROLES:
        raise TeamError(422, "Unknown project role")
    conn.execute("INSERT INTO project_roles(stream_id,user_id,role) VALUES(%s,%s,%s) ON CONFLICT(stream_id,user_id) DO UPDATE SET role=EXCLUDED.role",
                 (sid, target_uid, role))
    return get_stream(conn, uid, sid)


def commit_revision(conn, uid: str, sid: str, base_ver: int, stage: str, summary: str,
                    snapshot: dict, code_zip: Optional[bytes] = None, manifest: Optional[dict] = None) -> dict:
    st = _stream(conn, uid, sid)
    if str(st["modifier_user_id"]) != uid:
        raise TeamError(403, "Only the active project Modifier can commit changes")
    if base_ver != st["head_version"]:
        raise TeamError(409, f"Stale version {base_ver}; head is v{st['head_version']}")
    nv = st["head_version"] + 1
    key = _store_code(str(st["workspace_id"]), sid, nv, code_zip)
    conn.execute("INSERT INTO project_revisions(stream_id,version,author_id,author_role,stage,summary,snapshot_json,code_storage_key,code_manifest) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                 (sid, nv, uid, _user_role(conn, sid, uid), stage, (summary or "")[:300], Jsonb(snapshot), key, Jsonb(manifest or {})))
    conn.execute("UPDATE project_streams SET head_version=%s, status=%s, updated_at=now() WHERE id=%s",
                 (nv, snapshot.get("status", st["status"]), sid))
    return {"version": nv, "has_code": bool(key)}


def get_revision(conn, uid: str, sid: str, version: int) -> dict:
    _stream(conn, uid, sid)
    r = conn.execute("SELECT * FROM project_revisions WHERE stream_id=%s AND version=%s", (sid, version)).fetchone()
    if not r:
        raise TeamError(404, "Revision not found")
    return {"version": r["version"], "stage": r["stage"], "summary": r["summary"],
            "snapshot": r["snapshot_json"] or {}, "code_storage_key": r["code_storage_key"], "code_manifest": r["code_manifest"] or {}}


def rollback(conn, uid: str, sid: str, target_ver: int) -> dict:
    st = _stream(conn, uid, sid)
    if str(st["modifier_user_id"]) != uid:
        raise TeamError(403, "Only the active project Modifier can restore a version")
    tgt = get_revision(conn, uid, sid, target_ver)
    nv = st["head_version"] + 1
    conn.execute("INSERT INTO project_revisions(stream_id,version,author_id,author_role,stage,summary,snapshot_json,code_storage_key,code_manifest) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                 (sid, nv, uid, _user_role(conn, sid, uid), tgt["stage"], f"Restored v{target_ver}",
                  Jsonb(tgt["snapshot"]), tgt["code_storage_key"], Jsonb(tgt["code_manifest"])))
    conn.execute("UPDATE project_streams SET head_version=%s, status=%s, updated_at=now() WHERE id=%s",
                 (nv, tgt["snapshot"].get("status", st["status"]), sid))
    return {"version": nv}


def add_stage_note(conn, uid: str, sid: str, stage: str, target_ref: str, text: str) -> dict:
    st = _stream(conn, uid, sid)
    if require_member(conn, uid, str(st["workspace_id"])) == "guest":
        raise TeamError(403, "Guests cannot send notes")
    if stage not in STAGES:
        raise TeamError(422, "Stage must be research, council, or plan")
    clean = (text or "").strip()
    if not clean:
        raise TeamError(422, "Write a note first")
    nid = conn.execute("INSERT INTO stage_notes(stream_id,stage,target_ref,author_id,author_role,text) VALUES(%s,%s,%s,%s,%s,%s) RETURNING id, created_at",
                       (sid, stage, (target_ref or "")[:120], uid, _user_role(conn, sid, uid), clean[:2000])).fetchone()
    return {"id": str(nid["id"]), "stage": stage, "target_ref": target_ref, "author": _email(conn, uid),
            "author_role": _user_role(conn, sid, uid), "text": clean[:2000], "status": "open",
            "applied_version": None, "created_at": nid["created_at"].isoformat()}


def list_stage_notes(conn, uid: str, sid: str, stage: Optional[str] = None) -> list[dict]:
    _stream(conn, uid, sid)
    sql = ("SELECT n.*, u.email AS author FROM stage_notes n JOIN auth.users u ON u.id=n.author_id WHERE n.stream_id=%s"
           + (" AND n.stage=%s" if stage else "") + " ORDER BY n.created_at, n.id")
    rows = conn.execute(sql, (sid, stage) if stage else (sid,)).fetchall()
    return [{"id": str(r["id"]), "stage": r["stage"], "target_ref": r["target_ref"], "author": r["author"],
             "author_role": r["author_role"], "text": r["text"], "status": r["status"],
             "applied_version": r["applied_version"], "created_at": r["created_at"].isoformat()} for r in rows]


def mark_notes_applied(conn, uid: str, sid: str, note_ids: list[str], applied_version: int) -> int:
    st = _stream(conn, uid, sid)
    if str(st["modifier_user_id"]) != uid:
        raise TeamError(403, "Only the active project Modifier can apply team notes")
    if not note_ids:
        return 0
    return conn.execute("UPDATE stage_notes SET status='applied', applied_version=%s WHERE stream_id=%s AND id = ANY(%s::uuid[])",
                        (applied_version, sid, note_ids)).rowcount
