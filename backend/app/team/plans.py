"""Shared plans and team notes. A shared plan is a frozen copy of one plan version, published by its owner to a
workspace; members read it and add notes. Every function takes an open connection and the caller's user id and
checks access itself (the API connects as the database owner, so RLS does not apply here)."""
from __future__ import annotations

import json
import re

from psycopg.types.json import Jsonb

from .service import TeamError, _email, notify, require_member, role_of

MAX_PLAN_BYTES = 1_000_000
MAX_NOTE_CHARS = 1800   # an imported comment adds a short prefix and must stay within the local 2000-character limit
MAX_NOTES = 200
MAX_SUMMARY_IDS = 50
_PATH = re.compile(r"/[A-Za-z0-9_./-]{0,150}")   # a place in the plan, as the owner's comments name it


def _iso(v):
    return v.isoformat() if v else None


def _plan_row(conn, uid: str, plan_id: str) -> dict:
    """The shared plan, only if the caller belongs to its workspace (outsiders get the same 404 as a missing plan)."""
    row = conn.execute("SELECT sp.*, u.email AS owner_email FROM shared_plans sp JOIN auth.users u ON u.id = sp.owner_id "
                       "WHERE sp.id=%s", (plan_id,)).fetchone()
    if not row or role_of(conn, uid, str(row["workspace_id"])) is None:
        raise TeamError(404, "Plan not found")
    return row


def _require_owner(row: dict, uid: str) -> None:
    if str(row["owner_id"]) != uid:
        raise TeamError(403, "Only the person who shared the plan can do that")


def _note(r: dict, uid: str) -> dict:
    return {"id": str(r["id"]), "author_id": str(r["author_id"]), "author": r["author"], "path": r["path"],
            "text": r["text"], "created_at": _iso(r["created_at"]), "edited_at": _iso(r["edited_at"]),
            "imported": r["imported_at"] is not None, "mine": str(r["author_id"]) == uid}


_NOTE_SQL = ("SELECT n.id, n.author_id, u.email AS author, n.path, n.text, n.created_at, n.edited_at, n.imported_at "
             "FROM plan_notes n JOIN auth.users u ON u.id = n.author_id ")


def _clean_text(text: str) -> str:
    text = (text or "").strip()
    if not text:
        raise TeamError(422, "Write the note first")
    if len(text) > MAX_NOTE_CHARS:
        raise TeamError(422, f"A note can be at most {MAX_NOTE_CHARS} characters")
    return text


def publish(conn, uid: str, workspace_id: str, project_ref: str, name: str, version: int, summary: str | None, plan) -> dict:
    if require_member(conn, uid, workspace_id) == "guest":
        raise TeamError(403, "Guests cannot share plans")
    name, project_ref = (name or "").strip(), (project_ref or "").strip()
    if not name or len(name) > 120:
        raise TeamError(422, "The plan needs a name of up to 120 characters")
    if not project_ref or len(project_ref) > 80:
        raise TeamError(422, "The plan needs a project reference")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise TeamError(422, "The version must be 1 or more")
    if not isinstance(plan, dict):
        raise TeamError(422, "The plan must be a JSON object")
    if len(json.dumps(plan).encode("utf-8")) > MAX_PLAN_BYTES:
        raise TeamError(413, "The plan is too large to share")
    same = ("workspace_id=%s AND owner_id=%s AND project_ref=%s", (workspace_id, uid, project_ref))
    found = conn.execute(f"SELECT id FROM shared_plans WHERE {same[0]} AND version=%s", (*same[1], version)).fetchone()
    if found:                                                  # sharing the same version again changes nothing
        return {"id": str(found["id"]), "version": version, "existing": True}
    prev = conn.execute(f"SELECT id FROM shared_plans WHERE {same[0]} AND version<%s ORDER BY version DESC LIMIT 1",
                        (*same[1], version)).fetchone()
    row = conn.execute("INSERT INTO shared_plans(workspace_id, owner_id, project_ref, name, version, summary, plan, previous_id, created_at) "
                       "VALUES (%s,%s,%s,%s,%s,%s,%s,%s, clock_timestamp()) RETURNING id",
                       (workspace_id, uid, project_ref, name, version, (summary or "")[:500] or None, Jsonb(plan),
                        prev["id"] if prev else None)).fetchone()
    who = _email(conn, uid)
    for m in conn.execute("SELECT user_id FROM memberships WHERE workspace_id=%s AND user_id<>%s", (workspace_id, uid)).fetchall():
        notify(conn, m["user_id"], "plan_shared", "plan", row["id"], workspace_id,
               f"{who} shared a plan: {name} (v{version})", summary)
    return {"id": str(row["id"]), "version": version, "existing": False}


def list_plans(conn, uid: str, workspace_id: str) -> list[dict]:
    require_member(conn, uid, workspace_id)
    rows = conn.execute(
        "SELECT sp.id, sp.project_ref, sp.owner_id, u.email AS owner, sp.name, sp.version, sp.status, sp.created_at, "
        "       (SELECT count(*) FROM plan_notes n WHERE n.shared_plan_id = sp.id) AS notes "
        "FROM shared_plans sp JOIN auth.users u ON u.id = sp.owner_id WHERE sp.workspace_id=%s "
        "ORDER BY sp.created_at DESC, sp.version DESC LIMIT 200", (workspace_id,)).fetchall()
    return [{"id": str(r["id"]), "project_ref": r["project_ref"], "owner_id": str(r["owner_id"]), "owner": r["owner"],
             "name": r["name"], "version": r["version"], "status": r["status"], "created_at": _iso(r["created_at"]),
             "notes": r["notes"]} for r in rows]


def get_plan(conn, uid: str, plan_id: str) -> dict:
    row = _plan_row(conn, uid, plan_id)
    notes = conn.execute(_NOTE_SQL + "WHERE n.shared_plan_id=%s ORDER BY n.created_at, n.id", (plan_id,)).fetchall()
    return {"id": str(row["id"]), "workspace_id": str(row["workspace_id"]), "owner_id": str(row["owner_id"]),
            "owner": row["owner_email"], "project_ref": row["project_ref"], "name": row["name"], "version": row["version"],
            "summary": row["summary"], "plan": row["plan"], "status": row["status"], "created_at": _iso(row["created_at"]),
            "is_owner": str(row["owner_id"]) == uid, "can_moderate": _can_moderate(conn, uid, row["owner_id"], row["workspace_id"]),
            "notes": [_note(n, uid) for n in notes]}


def add_note(conn, uid: str, plan_id: str, path: str, text: str) -> dict:
    row = _plan_row(conn, uid, plan_id)
    text, path = _clean_text(text), path or ""   # the path is checked as given: whitespace or control characters are refused
    if path and not _PATH.fullmatch(path):
        raise TeamError(422, "That place in the plan is not valid")
    if row["status"] == "closed":
        raise TeamError(409, "This round is closed, so it takes no more notes")
    if conn.execute("SELECT count(*) AS n FROM plan_notes WHERE shared_plan_id=%s", (plan_id,)).fetchone()["n"] >= MAX_NOTES:
        raise TeamError(409, "This plan has reached its limit of notes")
    nid = conn.execute("INSERT INTO plan_notes(shared_plan_id, workspace_id, author_id, path, text, created_at) "
                       "VALUES (%s,%s,%s,%s,%s, clock_timestamp()) RETURNING id",
                       (plan_id, row["workspace_id"], uid, path, text)).fetchone()["id"]
    if str(row["owner_id"]) != uid:
        notify(conn, row["owner_id"], "plan_note", "plan", plan_id, str(row["workspace_id"]),
               f"{_email(conn, uid)} added a note on {row['name']}", text[:200])
    return _note(conn.execute(_NOTE_SQL + "WHERE n.id=%s", (nid,)).fetchone(), uid)


def _can_moderate(conn, uid: str, owner_id, workspace_id) -> bool:
    """The plan's owner, or an owner/admin of its workspace (who can still tidy a plan whose owner has left)."""
    return str(owner_id) == uid or role_of(conn, uid, str(workspace_id)) in ("owner", "admin")


def _own_note(conn, uid: str, note_id: str, moderator_may: bool = False) -> dict:
    """A note the caller may change: their own, or (when moderator_may) any note on a plan they may moderate."""
    r = conn.execute("SELECT n.id, n.author_id, n.shared_plan_id, sp.owner_id, sp.workspace_id FROM plan_notes n "
                     "JOIN shared_plans sp ON sp.id = n.shared_plan_id WHERE n.id=%s", (note_id,)).fetchone()
    if not r or role_of(conn, uid, str(r["workspace_id"])) is None:
        raise TeamError(404, "Note not found")
    if str(r["author_id"]) != uid and not (moderator_may and _can_moderate(conn, uid, r["owner_id"], r["workspace_id"])):
        raise TeamError(404, "Note not found")
    return r


def edit_note(conn, uid: str, note_id: str, text: str) -> dict:
    _own_note(conn, uid, note_id)
    conn.execute("UPDATE plan_notes SET text=%s, edited_at=clock_timestamp() WHERE id=%s", (_clean_text(text), note_id))
    return _note(conn.execute(_NOTE_SQL + "WHERE n.id=%s", (note_id,)).fetchone(), uid)


def delete_note(conn, uid: str, note_id: str) -> None:
    _own_note(conn, uid, note_id, moderator_may=True)
    conn.execute("DELETE FROM plan_notes WHERE id=%s", (note_id,))


def close_plan(conn, uid: str, plan_id: str) -> None:
    row = _plan_row(conn, uid, plan_id)
    if str(row["owner_id"]) != uid and role_of(conn, uid, str(row["workspace_id"])) not in ("owner", "admin"):
        raise TeamError(403, "Only the person who shared the plan or an admin can close it")
    conn.execute("UPDATE shared_plans SET status='closed' WHERE id=%s", (plan_id,))


def unimported_notes(conn, uid: str, plan_id: str) -> list[dict]:
    _require_owner(_plan_row(conn, uid, plan_id), uid)
    rows = conn.execute(_NOTE_SQL + "WHERE n.shared_plan_id=%s AND n.imported_at IS NULL ORDER BY n.created_at, n.id",
                        (plan_id,)).fetchall()
    return [_note(r, uid) for r in rows]


def mark_imported(conn, uid: str, plan_id: str, note_ids: list[str]) -> int:
    _require_owner(_plan_row(conn, uid, plan_id), uid)
    if not note_ids:
        return 0
    return conn.execute("UPDATE plan_notes SET imported_at=clock_timestamp() "
                        "WHERE shared_plan_id=%s AND id = ANY(%s::uuid[]) AND imported_at IS NULL",
                        (plan_id, list(note_ids))).rowcount


def plan_summaries(conn, uid: str, plan_ids: list[str]) -> dict[str, dict]:
    """Note counts for plans the caller shared (plans owned by someone else are left out)."""
    if len(plan_ids) > MAX_SUMMARY_IDS:
        raise TeamError(422, f"Ask about at most {MAX_SUMMARY_IDS} plans at a time")
    if not plan_ids:
        return {}
    rows = conn.execute(
        "SELECT sp.id, sp.status, count(n.id) AS notes, count(n.id) FILTER (WHERE n.imported_at IS NULL) AS new_notes "
        "FROM shared_plans sp LEFT JOIN plan_notes n ON n.shared_plan_id = sp.id "
        "WHERE sp.id = ANY(%s::uuid[]) AND sp.owner_id=%s GROUP BY sp.id", (list(plan_ids), uid)).fetchall()
    return {str(r["id"]): {"notes": r["notes"], "new_notes": r["new_notes"], "status": r["status"]} for r in rows}
