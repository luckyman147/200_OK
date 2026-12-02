"""Local sync between PROJECT_PLAN.md on disk and the team server's shared MD endpoint."""
from __future__ import annotations
import json
from pathlib import Path
from typing import Optional
from . import db, pipeline, plan_md, remote


def _ok(r) -> dict | list:
    if r.status_code >= 400:
        detail = remote._detail(r)
        if r.status_code == 404 and detail == "Not Found":
            detail = "Hosted team server is missing this route (needs backend redeploy)."
        raise remote.RemoteError(r.status_code, detail)
    return r.json() if r.content else {}


def md_file_path(pid: str) -> Path:
    p = db.one("SELECT build_dir FROM projects WHERE id=?", (pid,))
    if p and p.get("build_dir"):
        return Path(p["build_dir"]) / "PROJECT_PLAN.md"
    return db.ACTIVE_DIR / "shared-md" / f"{pid}.md"


def _write_local(pid: str, doc: dict) -> dict:
    fp = md_file_path(pid)
    fp.parent.mkdir(parents=True, exist_ok=True)
    fp.write_text(doc["content_md"], encoding="utf-8")
    db.x("UPDATE projects SET md_doc_id=?, md_version=? WHERE id=?", (doc["id"], doc["current_version"], pid))
    return {**doc, "local_path": str(fp)}


def share_md(pid: str, workspace_id: str, agent_name: str = "council") -> dict:
    p = db.one("SELECT * FROM projects WHERE id=?", (pid,))
    plan_row = pipeline.latest_plan(pid)
    plan = json.loads(plan_row["plan_json"]) if plan_row else None
    md = plan_md.render_project_md(p, plan)
    doc = _ok(remote.request("POST", f"/team/workspaces/{workspace_id}/md", json_body={
        "project_ref": pid, "title": p["name"], "content_md": md, "agent_name": agent_name,
    }))
    return _write_local(pid, doc)


def pull_md(pid: str, doc_id: Optional[str] = None) -> dict:
    p = db.one("SELECT md_doc_id FROM projects WHERE id=?", (pid,))
    did = doc_id or (p or {}).get("md_doc_id")
    if not did:
        raise ValueError("No shared Markdown plan linked to this project")
    return _write_local(pid, _ok(remote.request("GET", f"/team/md/{did}")))


def push_md(pid: str, agent_name: str = "agent", summary: str = "Updated plan") -> dict:
    p = db.one("SELECT md_doc_id, md_version FROM projects WHERE id=?", (pid,))
    if not p or not p.get("md_doc_id"):
        raise ValueError("No shared Markdown plan linked to this project")
    fp = md_file_path(pid)
    content = fp.read_text(encoding="utf-8") if fp.exists() else ""
    doc = _ok(remote.request("POST", f"/team/md/{p['md_doc_id']}/revisions", json_body={
        "base_version": int(p.get("md_version") or 1), "content_md": content,
        "agent_name": agent_name, "summary": summary,
    }))
    return _write_local(pid, doc)
