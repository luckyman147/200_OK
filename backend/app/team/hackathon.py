"""Shared Render-hosted hackathon timer, requirements, deliverables, and live teammate LLM activity."""
from __future__ import annotations

import json
from typing import Any

from . import service


def ensure_tables(conn) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS device_activity (
            user_id uuid NOT NULL,
            fingerprint text NOT NULL,
            activity jsonb NOT NULL DEFAULT '{}'::jsonb,
            updated_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (user_id, fingerprint)
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS workspace_hackathon (
            workspace_id uuid PRIMARY KEY,
            start_at text NOT NULL DEFAULT '',
            end_at text NOT NULL DEFAULT '',
            requirements text NOT NULL DEFAULT '',
            deliverables jsonb NOT NULL DEFAULT '[]'::jsonb,
            updated_by uuid,
            updated_at timestamptz NOT NULL DEFAULT now()
        )"""
    )


def upsert_activity(conn, uid: str, fingerprint: str, activity: dict[str, Any] | None) -> None:
    if not activity:
        return
    ensure_tables(conn)
    conn.execute(
        "INSERT INTO device_activity(user_id, fingerprint, activity, updated_at) VALUES (%s, %s, %s::jsonb, now()) "
        "ON CONFLICT (user_id, fingerprint) DO UPDATE SET activity = EXCLUDED.activity, updated_at = now()",
        (uid, fingerprint, json.dumps(activity)),
    )


def workspace_activity(conn, uid: str, workspace_id: str) -> list[dict[str, Any]]:
    service.require_member(conn, uid, workspace_id)
    ensure_tables(conn)
    rows = conn.execute(
        """SELECT m.user_id, u.email, m.role,
                  max(d.last_seen_at) > now() - make_interval(secs => %s) AS online,
                  (SELECT da.activity FROM device_activity da
                   WHERE da.user_id = m.user_id ORDER BY da.updated_at DESC LIMIT 1) AS activity,
                  (SELECT da.updated_at FROM device_activity da
                   WHERE da.user_id = m.user_id ORDER BY da.updated_at DESC LIMIT 1) AS activity_at
           FROM memberships m
           JOIN auth.users u ON u.id = m.user_id
           LEFT JOIN devices d ON d.user_id = m.user_id
           WHERE m.workspace_id = %s
           GROUP BY m.user_id, u.email, m.role
           ORDER BY m.joined_at""",
        (service.ONLINE_SECONDS, workspace_id),
    ).fetchall()
    return [
        {
            "user_id": str(r["user_id"]),
            "email": r["email"],
            "role": r["role"],
            "online": bool(r["online"]),
            "activity": r["activity"] or {},
            "updated_at": r["activity_at"].isoformat() if r["activity_at"] else None,
        }
        for r in rows
    ]


def get_hackathon(conn, uid: str, workspace_id: str) -> dict[str, Any]:
    service.require_member(conn, uid, workspace_id)
    ensure_tables(conn)
    row = conn.execute(
        "SELECT start_at, end_at, requirements, deliverables, updated_at FROM workspace_hackathon WHERE workspace_id = %s",
        (workspace_id,),
    ).fetchone()
    if not row:
        return {"start_at": "", "end_at": "", "requirements": "", "deliverables": [], "updated_at": None}
    return {
        "start_at": row["start_at"],
        "end_at": row["end_at"],
        "requirements": row["requirements"],
        "deliverables": row["deliverables"] or [],
        "updated_at": row["updated_at"].isoformat() if row["updated_at"] else None,
    }


def set_hackathon(conn, uid: str, workspace_id: str, data: dict[str, Any]) -> dict[str, Any]:
    service.require_admin(conn, uid, workspace_id)
    ensure_tables(conn)
    conn.execute(
        """INSERT INTO workspace_hackathon(workspace_id, start_at, end_at, requirements, deliverables, updated_by, updated_at)
           VALUES (%s, %s, %s, %s, %s::jsonb, %s, now())
           ON CONFLICT (workspace_id) DO UPDATE SET
             start_at = EXCLUDED.start_at,
             end_at = EXCLUDED.end_at,
             requirements = EXCLUDED.requirements,
             deliverables = EXCLUDED.deliverables,
             updated_by = EXCLUDED.updated_by,
             updated_at = now()""",
        (
            workspace_id,
            str(data.get("start_at", "")),
            str(data.get("end_at", "")),
            json.dumps(data.get("requirements", [])) if isinstance(data.get("requirements"), list) else str(data.get("requirements", "")),
            json.dumps(data.get("deliverables", [])),
            uid,
        ),
    )
    return get_hackathon(conn, uid, workspace_id)
