"""Dual timer management (Global Hackathon Timer + Per-Project Timers), progress & colleague sync."""
from __future__ import annotations
import json
from typing import Optional
from . import db

_STAGE_PCT = {"new": 10, "researched": 25, "planned": 50, "approved": 70, "building": 75, "built": 100}


def compute_progress(pid: str, status: str, approved_version: Optional[int]) -> tuple[int, int, int]:
    """Return (progress_pct, tasks_done, tasks_total) derived from pipeline stage and build tasks."""
    if not approved_version:
        return _STAGE_PCT.get(status, 10), 0, 0
    rows = db.q("SELECT status FROM build_tasks WHERE project_id=? AND approved_version=?", (pid, approved_version))
    if not rows:
        return _STAGE_PCT.get(status, 70), 0, 0
    done = sum(1 for r in rows if r["status"] == "done")
    total = len(rows)
    pct = 100 if status == "built" else min(99, 70 + round(30 * done / total))
    return pct, done, total


def _live_elapsed(row: dict, now: float) -> float:
    base = float(row.get("elapsed_seconds") or 0)
    if row.get("status") == "running" and row.get("started_at"):
        return base + max(0.0, now - float(row["started_at"]))
    return base


def _format_timer(row: dict, project: dict, now: float) -> dict:
    pct, done, total = compute_progress(project["id"], project["status"], project.get("approved_version"))
    target = int(row.get("target_seconds") or ((project.get("hours") or 24) * 3600))
    elapsed = _live_elapsed(row, now)
    status = row.get("status") or "idle"
    if status == "running" and target > 0 and elapsed >= target:
        elapsed, status = float(target), "done"
        if row.get("project_id"):
            db.x("UPDATE project_timers SET elapsed_seconds=?,started_at=NULL,status='done',updated_at=? WHERE project_id=?",
                 (elapsed, now, project["id"]))
    elif target > 0:
        elapsed = min(elapsed, float(target))
    return {
        "project_id": project["id"], "project_name": project["name"], "stage": project["status"],
        "owner_name": row.get("owner_name") or db.get_settings().get("display_name") or db.get_settings().get("profile_pseudo") or "",
        "target_seconds": target,
        "elapsed_seconds": round(elapsed, 1),
        "status": status, "pinned": bool(row.get("pinned", 0)),
        "progress_pct": pct, "tasks_done": done, "tasks_total": total, "updated_at": row.get("updated_at"),
    }


def ensure_project_timer(pid: str, hours: int, owner_name: str = "", pin: bool = False, start: bool = False) -> dict:
    now = db.now()
    row = db.one("SELECT * FROM project_timers WHERE project_id=?", (pid,))
    if not row:
        status = "running" if start else "idle"
        db.x("INSERT INTO project_timers(project_id,owner_name,target_seconds,elapsed_seconds,started_at,status,pinned,updated_at)"
             " VALUES(?,?,?,?,?,?,?,?)",
             (pid, owner_name, max(1, hours) * 3600, 0, now if start else None, status, int(pin), now))
        row = db.one("SELECT * FROM project_timers WHERE project_id=?", (pid,))
    proj = db.one("SELECT id,name,hours,status,approved_version FROM projects WHERE id=?", (pid,))
    return _format_timer(row, proj, now)


def update_project_timer(pid: str, *, action: Optional[str] = None, owner_name: Optional[str] = None,
                         target_hours: Optional[float] = None, pin: Optional[bool] = None) -> dict:
    proj = db.one("SELECT id,name,hours,status,approved_version FROM projects WHERE id=?", (pid,))
    ensure_project_timer(pid, proj.get("hours") or 24)
    row = db.one("SELECT * FROM project_timers WHERE project_id=?", (pid,))
    now = db.now()
    elapsed, status, started = _live_elapsed(row, now), row["status"], row["started_at"]
    target = max(60, int(round(target_hours * 3600)) if target_hours is not None else row["target_seconds"])
    if action == "start" and status != "running":
        if status == "done" or elapsed >= target:
            elapsed = 0.0
        status, started = "running", now
    elif action == "pause" and status == "running":
        status, started = "paused", None
    elif action == "reset":
        elapsed, status, started = 0.0, "idle", None
    elif action == "done":
        status, started = "done", None
    elif action == "pin":
        pin = True
    elif action == "unpin":
        pin = False
    if status == "running" and target > 0 and elapsed >= target:
        elapsed, status, started = float(target), "done", None
    elif target > 0:
        elapsed = min(elapsed, float(target))
    owner = owner_name if owner_name is not None else row["owner_name"]
    pinned = int(pin) if pin is not None else row["pinned"]
    db.x("UPDATE project_timers SET owner_name=?,target_seconds=?,elapsed_seconds=?,started_at=?,status=?,pinned=?,updated_at=? WHERE project_id=?",
         (owner, target, elapsed, started, status, pinned, now, pid))
    if target_hours is not None:
        db.x("UPDATE projects SET hours=?, updated_at=? WHERE id=?", (max(1, min(int(round(target_hours)), 720)), now, pid))
    return _format_timer(db.one("SELECT * FROM project_timers WHERE project_id=?", (pid,)), db.one("SELECT id,name,hours,status,approved_version FROM projects WHERE id=?", (pid,)), now)


def get_hackathon_timer() -> dict:
    h = dict(db.get_settings().get("hackathon_timer") or db.DEFAULTS["hackathon_timer"])
    now = db.now()
    if h.get("status") == "running" and h.get("ends_at"):
        rem = max(0.0, float(h["ends_at"]) - now)
        if rem <= 0:
            h["status"], h["ends_at"], h["paused_remaining"] = "done", None, 0.0
            db.set_settings({"hackathon_timer": dict(h)})
        h["remaining_seconds"] = round(rem, 1)
    else:
        default_rem = float(h.get("total_hours", 48)) * 3600
        paused_rem = h.get("paused_remaining")
        rem = 0.0 if h.get("status") == "done" else (float(paused_rem) if paused_rem is not None else default_rem)
        h["remaining_seconds"] = round(max(0.0, rem), 1)
    return h


def update_hackathon_timer(*, title: Optional[str] = None, total_hours: Optional[float] = None, action: Optional[str] = None) -> dict:
    h = dict(db.get_settings().get("hackathon_timer") or db.DEFAULTS["hackathon_timer"])
    now = db.now()
    if title is not None:
        h["title"] = title.strip()[:80] or "Hackathon"
    if total_hours is not None:
        h["total_hours"] = max(1, min(float(total_hours), 720))
        if h.get("status") == "idle":
            h["paused_remaining"] = h["total_hours"] * 3600
    if action == "start":
        paused_rem = h.get("paused_remaining")
        rem = float(h["total_hours"] * 3600) if (h.get("status") == "done" or paused_rem is None or float(paused_rem) <= 0) else float(paused_rem)
        h["ends_at"], h["status"], h["paused_remaining"] = now + rem, "running", None
    elif action == "pause" and h.get("status") == "running":
        rem = max(0.0, float(h.get("ends_at") or now) - now)
        h["paused_remaining"], h["ends_at"], h["status"] = rem, None, ("done" if rem <= 0 else "paused")
    elif action == "reset":
        h["ends_at"], h["status"], h["paused_remaining"] = None, "idle", h["total_hours"] * 3600
    db.set_settings({"hackathon_timer": h})
    return get_hackathon_timer()


def upsert_colleague_timer(data: dict) -> None:
    now = db.now()
    db.x("INSERT OR REPLACE INTO colleague_timers(member_id,project_id,room,owner_name,project_name,target_seconds,elapsed_seconds,started_at,status,stage,progress_pct,updated_at)"
         " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
         (data["member_id"], data["project_id"], data.get("room", ""), data["owner_name"], data["project_name"],
          int(data.get("target_seconds", 0)), float(data.get("elapsed_seconds", 0)), data.get("started_at"),
          data.get("status", "idle"), data.get("stage", "new"), int(data.get("progress_pct", 0)), now))


def dashboard_state() -> dict:
    now = db.now()
    projs = db.q("SELECT id,name,hours,status,approved_version,params,updated_at FROM projects ORDER BY updated_at DESC")
    rows = {r["project_id"]: r for r in db.q("SELECT * FROM project_timers")}
    items = []
    for p in projs:
        pr = json.loads(p.get("params") or "{}")
        t = _format_timer(rows.get(p["id"], {}), p, now)
        t.update(requirements=pr.get("requirements", ""), goals=pr.get("goals", ""))
        items.append(t)
    cols = db.q("SELECT * FROM colleague_timers ORDER BY updated_at DESC")
    for c in cols:
        tgt = int(c.get("target_seconds") or 0)
        el = _live_elapsed(c, now)
        if c.get("status") == "running" and tgt > 0 and el >= tgt:
            el, c["status"] = float(tgt), "done"
        elif tgt > 0:
            el = min(el, float(tgt))
        c["elapsed_seconds"] = round(el, 1)
    return {"hackathon": get_hackathon_timer(), "pinned": [i for i in items if i["pinned"]], "projects": items, "colleagues": cols}
