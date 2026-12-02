"""Serialize a project plan into PROJECT_PLAN.md with a signed, dated Modification Log (no SHA hashes)."""
from __future__ import annotations
import difflib
from datetime import datetime, timezone
from typing import Optional

_LOG_HDR = "## Modification Log\n| Ver | Date (UTC) | Author | Agent | Summary |\n| --- | --- | --- | --- | --- |"


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def render_project_md(project: dict, plan: Optional[dict]) -> str:
    p = plan or {}
    lines = [f"# {p.get('name') or project.get('name') or 'Project Plan'}", ""]
    if p.get("pitch") or project.get("description"):
        lines += [p.get("pitch") or project.get("description") or "", ""]
    if p.get("features"):
        lines += ["## Features"] + [f"- **[{f.get('priority', 'must')}] {f.get('title', '')}**: {f.get('why', '')}".rstrip(": ") for f in p["features"]] + [""]
    if p.get("stack"):
        lines += ["## Stack"] + [f"- **{k}**: {v}" for k, v in p["stack"].items() if v] + [""]
    if p.get("milestones"):
        lines += ["## Milestones"] + [f"- {m.get('title', '')} ({m.get('hours', 0)}h)" for m in p["milestones"]] + [""]
    if p.get("risks"):
        lines += ["## Risks"] + [f"- {r}" for r in p["risks"]] + [""]
    if p.get("file_tree"):
        lines += ["## Files"] + [f"- `{f.get('path', '')}` — {f.get('purpose', '')}" for f in p["file_tree"]] + [""]
    return "\n".join(lines).rstrip() + "\n\n" + _LOG_HDR + "\n"


def append_signature(md: str, version: int, author: str, agent: str, summary: str, when: Optional[str] = None) -> str:
    who = (author or "user").split("@")[0].replace("|", "/")[:40]
    ag = (agent or "agent").replace("|", "/")[:30]
    msg = (summary or "Updated plan").replace("\n", " ").replace("|", "/")[:140]
    row = f"| v{version} | {when or utc_now()} | {who} | {ag} | {msg} |"
    base = md.rstrip()
    if "## Modification Log" not in base:
        base += "\n\n" + _LOG_HDR
    return base + "\n" + row + "\n"


def compact_diff(old_md: str, new_md: str) -> str:
    return "".join(difflib.unified_diff(old_md.splitlines(True), new_md.splitlines(True), fromfile="prev", tofile="next", n=2))
