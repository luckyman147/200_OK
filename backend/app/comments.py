"""Comments pinned to the plan: on a selected piece of text or on a whole section. Open comments can be applied together,
which asks the plan editor to make exactly those changes and resolves the comments it applied."""
from __future__ import annotations

from typing import Optional

from . import db, pipeline, spec

MAX_OPEN = 100
LOCKED = ("approved", "building", "built")


def _section(path: str) -> str:
    """The plan section a place belongs to. The headline parts (name, pitch, differentiators, risks) are the "overview"."""
    top = path.strip("/").split("/")[0]
    if top in ("features", "stack", "differentiators", "risks", "objectives", "constraints"):
        return top  # the heading the user sees, not the specification section it belongs to
    found = spec.sections_for_paths([path])
    if found:
        return found[0]
    return "overview" if path.strip("/").split("/")[0] in ("name", "pitch", "differentiators", "risks", "") else path.strip("/").split("/")[0]


def list_comments(pid: str) -> list[dict]:
    return db.q("SELECT id, version, path, section, quote, text, status, created_at, resolved_version FROM plan_comments"
                " WHERE project_id=? ORDER BY id", (pid,))


def create(pid: str, path: str, quote: str, text: str, also: Optional[list[tuple[str, tuple]]] = None) -> dict:
    """Add an open comment. `also` are extra statements run in the same transaction (all saved, or none)."""
    text, quote, path = (text or "").strip(), (quote or "").strip(), (path or "").strip()
    if not text:
        raise ValueError("Write the comment first.")
    if path and not path.startswith("/"):
        raise ValueError("That place in the plan is not valid.")
    project = pipeline.project_row(pid)
    if project["status"] in LOCKED:
        raise ValueError("The plan is approved. Create a new version to comment on it.")
    cur = pipeline.latest_plan(pid)
    if not cur:
        raise ValueError("There is no plan yet. Run the council first.")
    if db.one("SELECT COUNT(*) AS n FROM plan_comments WHERE project_id=? AND status='open'", (pid,))["n"] >= MAX_OPEN:
        raise ValueError("There are too many open comments. Apply or delete some first.")
    c = db.conn()
    try:
        cid = c.execute("INSERT INTO plan_comments(project_id,version,path,section,quote,text,status,created_at) VALUES(?,?,?,?,?,?,'open',?)",
                        (pid, cur["version"], path, _section(path), quote[:600], text[:2000], db.now())).lastrowid
        for sql, params in also or []:
            c.execute(sql, params)
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()
    return db.one("SELECT * FROM plan_comments WHERE id=?", (cid,))


def update(pid: str, cid: int, text: Optional[str] = None, status: Optional[str] = None) -> None:
    if not db.one("SELECT 1 AS x FROM plan_comments WHERE id=? AND project_id=?", (cid, pid)):
        raise KeyError(cid)
    if status is not None and status not in ("open", "resolved"):
        raise ValueError("Unknown status")
    if text is not None:
        if not text.strip():
            raise ValueError("Write the comment first.")
        db.x("UPDATE plan_comments SET text=? WHERE id=?", (text.strip()[:2000], cid))
    if status is not None:
        db.x("UPDATE plan_comments SET status=? WHERE id=?", (status, cid))


def delete(pid: str, cid: int) -> None:
    db.x("DELETE FROM plan_comments WHERE id=? AND project_id=?", (cid, pid))


def apply(pid: str, ids: Optional[list[int]] = None) -> dict:
    """Ask the plan editor to make the changes the open comments ask for. Comments it applied are resolved; if it changed
    nothing, they stay open so nothing the team wrote is lost."""
    rows = [c for c in list_comments(pid) if c["status"] == "open" and (not ids or c["id"] in ids)]
    if not rows:
        raise ValueError("There are no open comments to apply.")
    lines = []
    for i, c in enumerate(rows, 1):
        where = c["path"] or "the whole section"
        quote = f' Selected text: "{c["quote"]}".' if c["quote"] else ""
        lines.append(f'{i}. Section: {spec.SECTIONS.get(c["section"], c["section"] or "plan")}. Location: {where}.{quote} Comment: {c["text"]}')
    message = ("Apply these comments from the team to the plan, one by one. Each comment says where it applies (a JSON path in "
               "the plan and the text that was selected). Change only what a comment asks for.\n" + "\n".join(lines))
    shown = "Comments: " + " | ".join(c["text"][:80] for c in rows[:3]) + (f" (+{len(rows) - 3} more)" if len(rows) > 3 else "")
    result = pipeline.plan_chat(pid, message, source="comments", shown=shown)
    if result["changed"]:
        marks = ",".join("?" * len(rows))
        db.x(f"UPDATE plan_comments SET status='resolved', resolved_version=? WHERE id IN ({marks})", (result["version"], *[c["id"] for c in rows]))
    result["resolved"] = [c["id"] for c in rows] if result["changed"] else []
    return result
