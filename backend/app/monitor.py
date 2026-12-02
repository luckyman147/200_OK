"""Local project folder tracking, live LLM activity snapshot, and AI coach recommendations."""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import db, providers

SKIP_DIRS = {"node_modules", ".git", "__pycache__", ".venv", "venv", "dist", "build", ".next"}
STAGE_PROGRESS = {"new": 15, "researched": 35, "planned": 60, "approved": 75, "building": 85, "built": 100}
GUARD_RULES = {
    "stay_in_scope": "Stay strictly within the project requirements; never suggest scope-creeping rewrites.",
    "no_destructive_cmds": "Never suggest destructive commands (rm -rf, DROP TABLE, force push) or exposing secrets.",
    "ground_in_files": "Only reference files that actually exist in Folder stats; never invent completed work.",
    "prioritize_deliverables": "Rank actions strictly by unfinished deliverables and remaining time.",
}
_DANGEROUS_RE = re.compile(r"\b(rm\s+-rf|drop\s+table|del\s+/f|git\s+reset\s+--hard)\b", re.IGNORECASE)


def _project_folder(project: dict[str, Any]) -> Path:
    if project.get("build_dir"):
        return Path(str(project["build_dir"]))
    slug = str(project.get("name") or project.get("id") or "project").lower().replace(" ", "-")[:40]
    return Path(db.get_settings()["projects_root"]) / slug


def scan_project_folder(project_id: str) -> dict[str, Any]:
    project = db.one("SELECT * FROM projects WHERE id = ?", (project_id,))
    if not project:
        return {"exists": False, "path": "", "file_count": 0, "top_dirs": [], "recent_files": [], "last_modified": None}
    root = _project_folder(project)
    if not root.exists() or not root.is_dir():
        return {"exists": False, "path": str(root), "file_count": 0, "top_dirs": [], "recent_files": [], "last_modified": None}

    files: list[tuple[float, str]] = []
    top_dirs = sorted([d.name for d in root.iterdir() if d.is_dir() and d.name not in SKIP_DIRS])[:10]
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fn in filenames:
            p = Path(dirpath) / fn
            try:
                files.append((p.stat().st_mtime, str(p.relative_to(root)).replace("\\", "/")))
            except OSError:
                pass
    files.sort(reverse=True)
    last_iso = datetime.fromtimestamp(files[0][0], tz=timezone.utc).isoformat() if files else None
    return {
        "exists": True,
        "path": str(root),
        "file_count": len(files),
        "top_dirs": top_dirs,
        "recent_files": [rel for _, rel in files[:8]],
        "last_modified": last_iso,
    }


def build_local_activity() -> dict[str, Any]:
    s = db.get_settings()
    projects = db.q("SELECT id, name, status, provider, model_strong, model_fast, updated_at FROM projects ORDER BY updated_at DESC LIMIT 1")
    p = dict(projects[0]) if projects else {}
    pid = p.get("id")
    runs = db.q("SELECT stage, status, started_at FROM runs WHERE project_id = ? ORDER BY started_at DESC LIMIT 1", (pid,)) if pid else []
    r = dict(runs[0]) if runs else {}
    prov = str(p.get("provider") or s.get("default_provider") or "claude")
    model = str(p.get("model_strong") or p.get("model_fast") or s.get(f"{prov}_model_strong") or s.get(f"{prov}_model_fast") or "")
    status = str(r.get("status") or "idle")
    stage = str(r.get("stage") or p.get("status") or "idle")
    return {
        "pseudo": s.get("profile_pseudo") or "",
        "avatar": s.get("profile_avatar") or "",
        "session_id": pid or "",
        "session_name": p.get("name") or "No active session",
        "provider": prov,
        "model": model,
        "stage": stage,
        "status": status,
        "progress_pct": STAGE_PROGRESS.get(str(p.get("status") or ""), 10),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


def recommend_next_steps(project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    project = db.one("SELECT * FROM projects WHERE id = ?", (project_id,))
    if not project:
        raise ValueError("Project not found")
    folder = scan_project_folder(project_id)
    s = db.get_settings()
    prov_id = str(project.get("provider") or s.get("default_provider") or "claude")
    prov = providers.get(prov_id)
    pending = [d.get("label") for d in (payload.get("deliverables") or []) if not d.get("done")]
    raw_reqs = payload.get("requirements")
    if isinstance(raw_reqs, list):
        req_text = ", ".join(str(r.get("label")) for r in raw_reqs if not r.get("done") and r.get("label")) or "All requirements checked"
    else:
        req_text = str(raw_reqs or "None specified")
    active_guards = [GUARD_RULES[g] for g in (payload.get("guards") or list(GUARD_RULES)) if g in GUARD_RULES]
    guard_block = "\n".join(f"- {rule}" for rule in active_guards)
    prompt = (
        f"You are a concise hackathon coach. Time left: {payload.get('time_left') or 'Not set'}.\n"
        f"Project: {project.get('name')} (stage: {project.get('status')}).\n"
        f"Unchecked requirements: {req_text}.\n"
        f"Unfinished deliverables: {', '.join(pending) if pending else 'None'}.\n"
        f"Folder stats: {folder['file_count']} files, recent: {', '.join(folder['recent_files'][:6])}.\n"
        f"Teammates active: {len(payload.get('teammates') or [])}.\n"
        + (f"AI GUARDRAILS (MUST FOLLOW):\n{guard_block}\n" if guard_block else "")
        + "Use simple, everyday words only. No jargon, no big words, no fluff.\n"
        + "Give 3-5 numbered steps. Each step must be 1 short sentence: what to do + why."
    )
    chunks: list[str] = []
    final_text = ""
    for kind, val in prov.stream(prompt, cwd=str(db.ACTIVE_DIR), mode="text", tier="fast", timeout=45):
        if kind == "delta" and isinstance(val, str):
            chunks.append(val)
        elif kind == "final" and isinstance(val, str) and val:
            final_text = val
    text = (final_text or "".join(chunks)).strip() or "No recommendation returned."
    if "no_destructive_cmds" in (payload.get("guards") or list(GUARD_RULES)):
        text = _DANGEROUS_RE.sub("[redacted-unsafe-cmd]", text)
    return {"recommendation": text, "folder": folder}
