"""The specification: what a plan must contain before it can be approved, and how its sections depend on each other."""
from __future__ import annotations

import hashlib
from typing import Optional

from . import structure as bigbang
from .schema import Plan

# Sections of the plan that can be regenerated one at a time, and what each one depends on (upstream -> downstream).
SECTIONS = {
    "requirements": "Requirements",
    "stories": "User stories",
    "architecture": "Architecture",
    "database": "Database",
    "api": "API",
    "milestones": "Milestones",
    "testing": "Testing",
    "file_tree": "Files to build",
}
SECTION_FIELDS = {
    "requirements": ["objectives", "requirements"], "stories": ["stories"], "architecture": ["architecture", "stack"],
    "database": ["database"], "api": ["api"], "milestones": ["milestones"], "testing": ["testing"], "file_tree": ["file_tree"],
}
DOWNSTREAM = {
    "requirements": ["stories", "architecture", "milestones", "testing"],
    "stories": ["testing"],
    "architecture": ["database", "api", "file_tree", "milestones"],
    "database": ["api"],
    "api": ["testing"],
}


class SpecError(ValueError):
    """The plan does not pass the approval checks."""

    def __init__(self, message: str, checks: list[dict], blocking: bool):
        super().__init__(message)
        self.checks = checks
        self.blocking = blocking


def is_legacy(plan: Plan) -> bool:
    """A plan made before the structured specification existed has none of its sections."""
    return not (plan.objectives or plan.requirements.functional or plan.requirements.non_functional or plan.stories
                or plan.architecture.summary or plan.testing.strategy)


def spec_hash(plan_json: str) -> str:
    return hashlib.sha256(plan_json.encode("utf-8")).hexdigest()[:16]


def _check(key: str, label: str, ok: bool, detail: str, blocking: bool) -> dict:
    return {"key": key, "label": label, "ok": ok, "blocking": blocking, "detail": detail}


def validate_plan(plan: Plan, hours: int) -> list[dict]:
    """Approval checks. A failed check with blocking=True stops approval; the others need an explicit "approve anyway".
    A plan in the older format has no specification sections, so none of its checks block."""
    legacy = is_legacy(plan)
    note = " (older plan format: ask the plan chat or regenerate the sections)" if legacy else ""
    b = (lambda v: v and not legacy)
    out = []
    out.append(_check("objectives", "Problem and objectives", bool(plan.pitch and plan.objectives),
                      "Add the problem and at least one objective." + note, b(True)))
    out.append(_check("users", "Target users", bool(plan.target_user.strip()), "Say who the product is for." + note, b(True)))
    out.append(_check("functional", "Functional requirements", bool(plan.requirements.functional),
                      "Add at least one functional requirement." + note, b(True)))
    out.append(_check("non_functional", "Non-functional requirements", bool(plan.requirements.non_functional),
                      "Add at least one (performance, security, usability).", False))
    stories_ok = bool(plan.stories) and all(s.acceptance for s in plan.stories)
    out.append(_check("stories", "User stories with acceptance criteria", stories_ok,
                      "Every user story needs at least one acceptance criterion." + note, b(True)))
    arch_ok = bool(plan.architecture.summary.strip()) and any(plan.stack.model_dump().values())
    out.append(_check("architecture", "Architecture and technology choices", arch_ok,
                      "Describe the architecture and choose the stack." + note, b(True)))
    needs_db = bool(plan.stack.data.strip())
    out.append(_check("database", "Database design", (not needs_db) or bool(plan.database),
                      "The stack stores data, so describe the tables." if needs_db else "Not needed.", False))
    needs_api = bool(plan.stack.backend.strip())
    out.append(_check("api", "API contracts", (not needs_api) or bool(plan.api),
                      "The stack has a backend, so describe its endpoints." if needs_api else "Not needed.", False))
    total = sum(m.hours for m in plan.milestones)
    out.append(_check("milestones", "Milestones within the time", bool(plan.milestones) and total <= hours,
                      f"Milestones add up to {total:g} of {hours} hours." if plan.milestones else "Add development milestones.", b(True)))
    out.append(_check("testing", "Testing strategy", bool(plan.testing.strategy.strip()),
                      "Say how the project will be tested.", False))
    problems = bigbang.validate_structure([f.path for f in plan.file_tree], plan.structure)
    more = f" (+{len(problems) - 3} more)" if len(problems) > 3 else ""
    out.append(_check("structure", "Project structure", not problems, "; ".join(problems[:3]) + more, False))
    return out


def failed(checks: list[dict]) -> tuple[list[dict], list[dict]]:
    """(blocking failures, warnings)."""
    return ([c for c in checks if not c["ok"] and c["blocking"]], [c for c in checks if not c["ok"] and not c["blocking"]])


def sections_for_paths(paths: list[str]) -> list[str]:
    """Which plan sections a jsonpatch touches."""
    top = {
        "objectives": "requirements", "requirements": "requirements", "constraints": "requirements", "features": "requirements",
        "target_user": "requirements", "stories": "stories", "architecture": "architecture", "stack": "architecture",
        "database": "database", "api": "api", "milestones": "milestones", "testing": "testing", "file_tree": "file_tree",
    }
    hit: list[str] = []
    for p in paths:
        sec: Optional[str] = top.get(p.strip("/").split("/")[0])
        if sec and sec not in hit:
            hit.append(sec)
    return hit


def affected_sections(changed: list[str]) -> list[str]:
    """Sections downstream of what changed, not counting the ones that changed themselves."""
    out: list[str] = []
    stack = list(changed)
    while stack:
        for d in DOWNSTREAM.get(stack.pop(), []):
            if d not in out and d not in changed:
                out.append(d)
                stack.append(d)
    return [s for s in SECTIONS if s in out]
