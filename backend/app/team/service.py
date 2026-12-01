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
