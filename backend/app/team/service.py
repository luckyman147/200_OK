"""Team logic. Every function takes an open connection and the caller's user id, and checks permissions itself
(the API connects as the database owner, so RLS does not apply here)."""
from __future__ import annotations

import re

ONLINE_SECONDS = 60
ROLES_INVITABLE = ("admin", "member", "guest")
_B64 = re.compile(r"^[A-Za-z0-9+/_=-]{20,256}$")
_FP = re.compile(r"^[A-Za-z0-9:_-]{8,128}$")


class TeamError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


# ---- devices ("has the app") -------------------------------------------------------------------------

def register_device(conn, uid: str, public_key: str, fingerprint: str, label: str | None) -> dict:
    if not _B64.match(public_key or ""):
        raise TeamError(422, "public_key must be base64 text")
    if not _FP.match(fingerprint or ""):
        raise TeamError(422, "fingerprint has an invalid format")
    return conn.execute(
        "INSERT INTO devices(user_id, public_key, fingerprint, label) VALUES (%s,%s,%s,%s) "
        "ON CONFLICT (user_id, fingerprint) DO UPDATE SET last_seen_at = now(), "
        "label = COALESCE(EXCLUDED.label, devices.label) "
        "RETURNING id, fingerprint, last_seen_at",
        (uid, public_key, fingerprint, (label or "")[:80] or None)).fetchone()


def heartbeat(conn, uid: str, fingerprint: str) -> None:
    n = conn.execute("UPDATE devices SET last_seen_at = now() WHERE user_id=%s AND fingerprint=%s",
                     (uid, fingerprint)).rowcount
    if not n:
        raise TeamError(404, "Unknown device: register it first")


def search_people(conn, uid: str, q: str) -> list[dict]:
    """People who have the app, by email prefix. Only registered-device users are ever returned."""
    q = (q or "").strip().lower()
    if len(q) < 3:
        raise TeamError(422, "Type at least 3 characters")
    like = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    rows = conn.execute(
        "SELECT u.id, u.email, array_agg(d.fingerprint) AS fingerprints, "
        "       max(d.last_seen_at) > now() - make_interval(secs => %s) AS online "
        "FROM auth.users u JOIN devices d ON d.user_id = u.id "
        "WHERE lower(u.email) LIKE %s AND u.id <> %s GROUP BY u.id, u.email ORDER BY u.email LIMIT 10",
        (ONLINE_SECONDS, like, uid)).fetchall()
    return [{"user_id": str(r["id"]), "email": r["email"], "fingerprints": r["fingerprints"],
             "online": bool(r["online"])} for r in rows]


# ---- workspaces --------------------------------------------------------------------------------------

def create_workspace(conn, uid: str, name: str) -> dict:
    name = (name or "").strip()
    if not 1 <= len(name) <= 80:
        raise TeamError(422, "Workspace name must be 1-80 characters")
    ws = conn.execute("INSERT INTO workspaces(name, created_by) VALUES (%s,%s) RETURNING id, name",
                      (name, uid)).fetchone()
    conn.execute("INSERT INTO memberships(workspace_id, user_id, role) VALUES (%s,%s,'owner')", (ws["id"], uid))
    return {"id": str(ws["id"]), "name": ws["name"], "role": "owner"}


def my_workspaces(conn, uid: str) -> list[dict]:
    rows = conn.execute("SELECT w.id, w.name, m.role FROM memberships m JOIN workspaces w ON w.id = m.workspace_id "
                        "WHERE m.user_id = %s ORDER BY w.created_at", (uid,)).fetchall()
    return [{"id": str(r["id"]), "name": r["name"], "role": r["role"]} for r in rows]


def role_of(conn, uid: str, workspace_id: str) -> str | None:
    r = conn.execute("SELECT role FROM memberships WHERE workspace_id=%s AND user_id=%s",
                     (workspace_id, uid)).fetchone()
    return r["role"] if r else None


def require_member(conn, uid: str, workspace_id: str) -> str:
    role = role_of(conn, uid, workspace_id)
    if role is None:  # same answer for "does not exist" and "not yours": do not leak workspace ids
        raise TeamError(404, "Workspace not found")
    return role


def require_admin(conn, uid: str, workspace_id: str) -> str:
    role = require_member(conn, uid, workspace_id)
    if role not in ("owner", "admin"):
        raise TeamError(403, "Admins only")
    return role


def members(conn, uid: str, workspace_id: str) -> list[dict]:
    require_member(conn, uid, workspace_id)
    rows = conn.execute("SELECT m.user_id, u.email, m.role, m.joined_at FROM memberships m "
                        "JOIN auth.users u ON u.id = m.user_id WHERE m.workspace_id=%s ORDER BY m.joined_at",
                        (workspace_id,)).fetchall()
    return [{"user_id": str(r["user_id"]), "email": r["email"], "role": r["role"],
             "joined_at": r["joined_at"].isoformat()} for r in rows]


def remove_member(conn, uid: str, workspace_id: str, target: str) -> None:
    role = require_member(conn, uid, workspace_id)
    trole = role_of(conn, target, workspace_id)
    if trole is None:
        raise TeamError(404, "Member not found")
    if trole == "owner":
        raise TeamError(403, "The owner cannot be removed")
    if target != uid and (role not in ("owner", "admin") or (trole == "admin" and role != "owner")):
        raise TeamError(403, "Not allowed")
    conn.execute("DELETE FROM memberships WHERE workspace_id=%s AND user_id=%s", (workspace_id, target))
    # The client must rotate the workspace key after this call (see plan: E2E key rotation).


# ---- invites -----------------------------------------------------------------------------------------

def create_invite(conn, uid: str, workspace_id: str, invitee_user_id: str, role: str) -> dict:
    require_admin(conn, uid, workspace_id)
    if role not in ROLES_INVITABLE:
        raise TeamError(422, "Role must be admin, member or guest")
    if invitee_user_id == uid:
        raise TeamError(422, "You cannot invite yourself")
    if not conn.execute("SELECT 1 FROM devices WHERE user_id=%s LIMIT 1", (invitee_user_id,)).fetchone():
        raise TeamError(409, "That person has not installed the app yet")
    if role_of(conn, invitee_user_id, workspace_id):
        raise TeamError(409, "Already a member")
    conn.execute("UPDATE invites SET status='expired' WHERE workspace_id=%s AND invitee_user_id=%s "
                 "AND status='pending' AND expires_at <= now()", (workspace_id, invitee_user_id))
    try:
        inv = conn.execute("INSERT INTO invites(workspace_id, invitee_user_id, invited_by, role) "
                           "VALUES (%s,%s,%s,%s) RETURNING id, expires_at",
                           (workspace_id, invitee_user_id, uid, role)).fetchone()
    except Exception as e:  # partial unique index: one pending invite per person per workspace
        if getattr(e, "sqlstate", "") == "23505":
            raise TeamError(409, "An invite is already pending")
        raise
    ws = conn.execute("SELECT name FROM workspaces WHERE id=%s", (workspace_id,)).fetchone()
    notify(conn, invitee_user_id, "invite", "invite", inv["id"], workspace_id,
           f"{_email(conn, uid)} invited you to {ws['name']}", f"Role: {role}")
    return {"id": str(inv["id"]), "workspace_id": workspace_id, "workspace_name": ws["name"],
            "invitee_user_id": invitee_user_id, "role": role, "expires_at": inv["expires_at"].isoformat()}


def my_invites(conn, uid: str) -> list[dict]:
    rows = conn.execute(
        "SELECT i.id, i.workspace_id, w.name AS workspace_name, i.role, i.expires_at, u.email AS invited_by_email "
        "FROM invites i JOIN workspaces w ON w.id = i.workspace_id JOIN auth.users u ON u.id = i.invited_by "
        "WHERE i.invitee_user_id=%s AND i.status='pending' AND i.expires_at > now() ORDER BY i.created_at DESC",
        (uid,)).fetchall()
    return [{"id": str(r["id"]), "workspace_id": str(r["workspace_id"]), "workspace_name": r["workspace_name"],
             "role": r["role"], "invited_by": r["invited_by_email"], "expires_at": r["expires_at"].isoformat()}
            for r in rows]


def respond_to_invite(conn, uid: str, invite_id: str, accept: bool) -> dict:
    inv = conn.execute("SELECT * FROM invites WHERE id=%s AND invitee_user_id=%s AND status='pending' "
                       "AND expires_at > now() FOR UPDATE", (invite_id, uid)).fetchone()
    if not inv:
        raise TeamError(404, "Invite not found, expired, or already answered")
    if accept:
        conn.execute("INSERT INTO memberships(workspace_id, user_id, role) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                     (inv["workspace_id"], uid, inv["role"]))
    conn.execute("UPDATE invites SET status=%s WHERE id=%s", ("accepted" if accept else "declined", inv["id"]))
    return {"status": "accepted" if accept else "declined", "workspace_id": str(inv["workspace_id"])}


def revoke_invite(conn, uid: str, workspace_id: str, invite_id: str) -> None:
    require_admin(conn, uid, workspace_id)
    n = conn.execute("UPDATE invites SET status='revoked' WHERE id=%s AND workspace_id=%s AND status='pending'",
                     (invite_id, workspace_id)).rowcount
    if not n:
        raise TeamError(404, "Pending invite not found")


# ---- files, shares, notifications ---------------------------------------------------------------------

MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_RECIPIENTS = 20
_BAD_NAME_CHARS = {"/", chr(92), ":", "*", "?", '"', "<", ">", "|"}


def _email(conn, uid: str) -> str:
    r = conn.execute("SELECT email FROM auth.users WHERE id=%s", (uid,)).fetchone()
    return (r or {}).get("email") or "Someone"


def clean_name(name: str) -> str:
    n = "".join("_" if (c in _BAD_NAME_CHARS or ord(c) < 32) else c for c in (name or "").strip()).strip(". ")[:200]
    if not n:
        raise TeamError(422, "The file needs a name")
    return n


def human_size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / 1024 / 1024:.1f} MB"


def notify(conn, user_id: str, type_: str, resource_type: str, resource_id, workspace_id, title: str, body: str | None) -> None:
    conn.execute("INSERT INTO notifications(user_id, workspace_id, type, resource_type, resource_id, title, body) "
                 "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                 (user_id, workspace_id, type_, resource_type, resource_id, title[:200], (body or "")[:400] or None))


def create_file(conn, uid: str, workspace_id: str, name: str, size: int, mime: str | None, path: str) -> dict:
    role = require_member(conn, uid, workspace_id)
    if role == "guest":
        raise TeamError(403, "Guests cannot upload files")
    r = conn.execute("INSERT INTO files(workspace_id, uploader_id, name, size, mime, storage_path) "
                     "VALUES (%s,%s,%s,%s,%s,%s) RETURNING id, created_at",
                     (workspace_id, uid, clean_name(name), size, (mime or "")[:100] or None, path)).fetchone()
    return {"id": str(r["id"]), "name": clean_name(name), "size": size, "created_at": r["created_at"].isoformat()}


def _file_row(conn, uid: str, file_id: str):
    """The file, only if the caller uploaded it or it was shared with them, and still belongs to its workspace
    (leaving or being removed ends access to what was shared there)."""
    row = conn.execute("SELECT f.* FROM files f WHERE f.id=%s AND (f.uploader_id=%s OR EXISTS "
                       "(SELECT 1 FROM shares s WHERE s.file_id=f.id AND s.to_user=%s))", (file_id, uid, uid)).fetchone()
    if not row or role_of(conn, uid, str(row["workspace_id"])) is None:
        raise TeamError(404, "File not found")
    return row


def list_files(conn, uid: str, workspace_id: str) -> list[dict]:
    require_member(conn, uid, workspace_id)
    rows = conn.execute(
        "SELECT f.id, f.name, f.size, f.created_at, f.uploader_id, u.email AS uploader, "
        "       (f.uploader_id = %s) AS mine "
        "FROM files f JOIN auth.users u ON u.id = f.uploader_id "
        "WHERE f.workspace_id=%s AND (f.uploader_id=%s OR EXISTS (SELECT 1 FROM shares s WHERE s.file_id=f.id AND s.to_user=%s)) "
        "ORDER BY f.created_at DESC LIMIT 200", (uid, workspace_id, uid, uid)).fetchall()
    return [{"id": str(r["id"]), "name": r["name"], "size": r["size"], "created_at": r["created_at"].isoformat(),
             "uploader": r["uploader"], "mine": bool(r["mine"])} for r in rows]


def share_file(conn, uid: str, file_id: str, to_user_ids: list[str], message: str | None) -> dict:
    f = _file_row(conn, uid, file_id)
    if str(f["uploader_id"]) != uid:
        require_admin(conn, uid, str(f["workspace_id"]))  # only the uploader or an admin re-shares
    ids = list(dict.fromkeys(to_user_ids or []))
    if not ids:
        raise TeamError(422, "Choose at least one person")
    if len(ids) > MAX_RECIPIENTS:
        raise TeamError(422, f"Share with at most {MAX_RECIPIENTS} people at a time")
    ws = str(f["workspace_id"])
    sender = _email(conn, uid)
    msg = (message or "").strip()[:300] or None
    sent = 0
    for to in ids:
        if to == uid:
            continue
        if role_of(conn, to, ws) is None:
            raise TeamError(422, "You can only share with members of this workspace")
        r = conn.execute("INSERT INTO shares(workspace_id, file_id, from_user, to_user, message) VALUES (%s,%s,%s,%s,%s) "
                         "ON CONFLICT (file_id, to_user) DO NOTHING RETURNING id", (ws, file_id, uid, to, msg)).fetchone()
        if r:
            sent += 1
            body = f"{f['name']} ({human_size(f['size'])})" + (f" - {msg}" if msg else "")
            notify(conn, to, "file_shared", "file", file_id, ws, f"{sender} shared a file with you", body)
    return {"shared": sent}


def file_for_download(conn, uid: str, file_id: str) -> dict:
    f = _file_row(conn, uid, file_id)
    return {"name": f["name"], "mime": f["mime"], "path": f["storage_path"]}


def list_notifications(conn, uid: str, unread: bool = False) -> list[dict]:
    rows = conn.execute("SELECT id, type, resource_type, resource_id, workspace_id, title, body, created_at, read_at "
                        "FROM notifications WHERE user_id=%s" + (" AND read_at IS NULL" if unread else "") +
                        " ORDER BY created_at DESC LIMIT 50", (uid,)).fetchall()
    return [{"id": str(r["id"]), "type": r["type"], "resource_type": r["resource_type"],
             "resource_id": str(r["resource_id"]), "workspace_id": str(r["workspace_id"]) if r["workspace_id"] else None,
             "title": r["title"], "body": r["body"], "created_at": r["created_at"].isoformat(),
             "read": r["read_at"] is not None} for r in rows]


def mark_read(conn, uid: str, notification_id: str | None) -> int:
    if notification_id:
        return conn.execute("UPDATE notifications SET read_at=now() WHERE id=%s AND user_id=%s AND read_at IS NULL",
                            (notification_id, uid)).rowcount
    return conn.execute("UPDATE notifications SET read_at=now() WHERE user_id=%s AND read_at IS NULL", (uid,)).rowcount
