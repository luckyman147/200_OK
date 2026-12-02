"""Share a plan with the team and bring the team's notes back. The local side of the shared-plan feature: the plan
lives in this account's database; a frozen copy of one version goes to the team server (through the /remote relay),
and the notes teammates write on it are imported as ordinary plan comments that "Apply comments" can act on."""
from __future__ import annotations

import json
from typing import Optional

from . import comments, db, pipeline, remote
from .stream_snap import pack_build_dir, unpack_build_dir  # noqa: F401

# What the plan editor calls the places a note can be on (first path segment); anything else is shown as written.
SECTIONS = {
    "features": "Features", "stack": "Stack", "differentiators": "What makes it different", "risks": "Risks",
    "objectives": "Objectives", "constraints": "Constraints", "requirements": "Requirements", "stories": "User stories",
    "architecture": "Architecture", "database": "Database", "api": "API", "milestones": "Milestones",
    "testing": "Testing", "file_tree": "Files to build",
}
LOCKED_MESSAGE = "The plan is approved. Create a new version to comment on it."


def _ok(r) -> dict | list:
    if r.status_code >= 400:
        detail = remote._detail(r)
        if r.status_code == 404 and detail == "Not Found":
            detail = "Hosted team server is missing this route (needs backend redeploy)."
        raise remote.RemoteError(r.status_code, detail)
    return r.json()


def share(pid: str, workspace_id: str, version: Optional[int] = None) -> dict:
    """Publish one plan version (the latest unless told otherwise) to a workspace. Only the name, version, summary
    and plan leave this computer: no research, chat, comments or folder paths."""
    project = pipeline.project_row(pid)  # KeyError when the project does not exist
    if version is None:
        row = pipeline.latest_plan(pid)
    else:
        row = db.one("SELECT * FROM plan_versions WHERE project_id=? AND version=?", (pid, version))
    if not row:
        raise ValueError("There is no plan yet." if version is None else "Version not found")
    plan = json.loads(row["plan_json"])
    body = {"project_ref": pid, "name": plan.get("name") or project["name"] or "Plan", "version": row["version"],
            "summary": row.get("summary") or None, "plan": plan}
    d = _ok(remote.request("POST", f"/team/workspaces/{workspace_id}/plans", json_body=body))
    db.x("INSERT OR IGNORE INTO plan_shares(project_id,version,shared_id,workspace_id,shared_at) VALUES(?,?,?,?,?)",
         (pid, d["version"], d["id"], workspace_id, db.now()))
    return {"shared_id": d["id"], "version": d["version"], "workspace_id": workspace_id, "existing": d["existing"]}


def list_shares(pid: str) -> list[dict]:
    """The rounds shared from this project, newest first, with note counts from the server when it can be reached."""
    rows = db.q("SELECT shared_id, version, workspace_id, shared_at FROM plan_shares WHERE project_id=? ORDER BY version DESC", (pid,))
    counts: dict = {}
    if rows:
        try:
            counts = _ok(remote.request("POST", "/team/plans/summary", json_body={"ids": [r["shared_id"] for r in rows]}))
        except remote.RemoteError:
            counts = {}  # offline: the local list still shows what was shared
    return [{**r, "notes": counts.get(r["shared_id"], {}).get("notes"), "new_notes": counts.get(r["shared_id"], {}).get("new_notes"),
             "status": counts.get(r["shared_id"], {}).get("status")} for r in rows]


def _label(author: str, version: int, path: str) -> str:
    name = (author or "someone").split("@")[0][:40]
    top = path.strip("/").split("/")[0] if path else ""
    return f"{name} (v{version}, {SECTIONS.get(top, top.replace('_', ' ').capitalize())}): " if top else f"{name} (v{version}): "


def _mark(shared_id: str, note_ids: list[str]) -> None:
    if not note_ids:
        return
    try:
        _ok(remote.request("POST", f"/team/plans/{shared_id}/notes/mark-imported", json_body={"note_ids": note_ids}))
    except remote.RemoteError:
        pass  # the server may be asleep: these notes are recorded here, so the next import skips them and tries again


def import_notes(pid: str) -> dict:
    """Turn the teammates' new notes (from every shared round of this project) into open plan comments.
    A note already recorded locally is never imported twice, even when the server could not be told earlier."""
    project = pipeline.project_row(pid)
    shares = db.q("SELECT shared_id, version FROM plan_shares WHERE project_id=? ORDER BY version", (pid,))
    fetched, skipped = [], 0
    for s in shares:
        try:
            fetched.append((s, _ok(remote.request("GET", f"/team/plans/{s['shared_id']}/notes/unimported"))))
        except remote.RemoteError as e:
            if e.status not in (403, 404):
                raise  # asleep or broken: try again later
            skipped += 1  # gone for good (a workspace the owner left or that was deleted): the other rounds still import
    done = {r["note_id"] for r in db.q("SELECT note_id FROM imported_notes WHERE project_id=?", (pid,))}
    fresh = [n["id"] for _, notes in fetched for n in notes if n["id"] not in done]
    if fresh and project["status"] in comments.LOCKED:
        raise ValueError(LOCKED_MESSAGE)  # nothing is created and nothing is marked
    imported, failure = 0, None
    for s, notes in fetched:
        for n in notes:
            if n["id"] in done:
                continue
            try:
                comments.create(pid, n.get("path") or "", "", _label(n.get("author", ""), s["version"], n.get("path") or "") + n["text"],
                                also=[("INSERT OR IGNORE INTO imported_notes(note_id,project_id,imported_at) VALUES(?,?,?)", (n["id"], pid, db.now()))])
            except ValueError as e:  # for example too many open comments: keep what was imported, report the rest
                failure = e
                break
            done.add(n["id"])
            imported += 1
        if failure:
            break
    for s, notes in fetched:  # tell the server about everything recorded here, including notes from an earlier failed marking
        _mark(s["shared_id"], [n["id"] for n in notes if n["id"] in done])
    if failure:
        raise failure
    return {"imported": imported, **({"skipped": skipped} if skipped else {})}
