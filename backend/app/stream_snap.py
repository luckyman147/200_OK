"""Project snapshot & build_dir ZIP archive helpers for shared version control."""
from __future__ import annotations
import hashlib, io, json, os, zipfile
from pathlib import Path
from typing import Optional
from . import db

_IGNORE_DIRS = {"node_modules", ".git", ".venv", "venv", "__pycache__", "dist", "build", ".next", ".pytest_cache"}


def pack_build_dir(build_dir: Optional[str]) -> tuple[Optional[bytes], dict]:
    """Zip source files in build_dir (ignoring caches/deps) and return (bytes, manifest)."""
    if not build_dir:
        return None, {}
    root = Path(build_dir)
    if not root.exists():
        return None, {}
    buf, manifest = io.BytesIO(), {}
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for cur, dirs, files in os.walk(root):
            dirs[:] = sorted(d for d in dirs if d not in _IGNORE_DIRS)
            for fn in sorted(files):
                fp = Path(cur) / fn
                rel = fp.relative_to(root).as_posix()
                data = fp.read_bytes()
                manifest[rel] = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
                zf.writestr(rel, data)
    return (buf.getvalue() if manifest else None), manifest


def unpack_build_dir(zip_bytes: Optional[bytes], target_dir: str) -> None:
    """Safely extract a code archive into target_dir (guarding against path traversal)."""
    if not zip_bytes:
        return
    root = Path(target_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            dest = (root / info.filename).resolve()
            if not str(dest).startswith(str(root)):
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(zf.read(info.filename))


def project_snapshot(pid: str) -> dict:
    """Serialize local project state (brief, research, council, plan, build tasks) for sharing."""
    p = db.one("SELECT * FROM projects WHERE id=?", (pid,))
    plan_row = db.one("SELECT plan_json, version FROM plan_versions WHERE project_id=? ORDER BY version DESC LIMIT 1", (pid,))
    items = db.q("SELECT repo,url,stars,stack,gap,summary,frameworks,advantages,missing,meta,selected FROM research_items WHERE project_id=?", (pid,))
    notes = db.q("SELECT persona,anchor,note FROM council_notes WHERE project_id=?", (pid,))
    return {
        "name": p["name"], "description": p["description"], "hours": p["hours"],
        "params": json.loads(p.get("params") or "{}"), "status": p["status"], "draft": p.get("draft"),
        "items": items, "notes": notes,
        "plan": json.loads(plan_row["plan_json"]) if plan_row else None,
        "local_plan_version": plan_row["version"] if plan_row else None,
    }


def apply_snapshot(pid: str, snap: dict, code_zip: Optional[bytes] = None) -> None:
    """Overwrite local project state from a pulled shared revision."""
    p = db.one("SELECT * FROM projects WHERE id=?", (pid,))
    db.x("UPDATE projects SET name=?,description=?,hours=?,params=?,status=?,draft=?,updated_at=? WHERE id=?",
         (snap.get("name") or p["name"], snap.get("description") or p["description"],
          int(snap.get("hours") or p["hours"] or 24), json.dumps(snap.get("params") or {}),
          snap.get("status") or p["status"], snap.get("draft"), db.now(), pid))
    if snap.get("items") is not None:
        db.x("DELETE FROM research_items WHERE project_id=?", (pid,))
        for i in snap["items"]:
            db.x("INSERT INTO research_items(project_id,repo,url,stars,stack,gap,summary,frameworks,advantages,missing,meta,selected) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                 (pid, i["repo"], i.get("url", ""), i.get("stars", 0), i.get("stack", ""), i.get("gap", ""),
                  i.get("summary", ""), i.get("frameworks", "[]"), i.get("advantages", "[]"),
                  i.get("missing", "[]"), i.get("meta", "{}"), int(i.get("selected", 1))))
    if snap.get("notes") is not None:
        db.x("DELETE FROM council_notes WHERE project_id=?", (pid,))
        for n in snap["notes"]:
            db.x("INSERT INTO council_notes(project_id,persona,anchor,note) VALUES(?,?,?,?)",
                 (pid, n["persona"], n["anchor"], n["note"]))
    if snap.get("plan"):
        cur = db.one("SELECT MAX(version) AS v FROM plan_versions WHERE project_id=?", (pid,))
        nv = (cur["v"] or 0) + 1
        db.x("INSERT INTO plan_versions(project_id,version,plan_json,patch_json,source,created_at,summary) VALUES(?,?,?,?,?,?,?)",
             (pid, nv, json.dumps(snap["plan"]), "[]", "stream_pull", db.now(), "Synced from team stream"))
    if code_zip:
        bdir = p.get("build_dir") or str(Path(db.get_settings()["projects_root"]) / pid)
        unpack_build_dir(code_zip, bdir)
        db.x("UPDATE projects SET build_dir=? WHERE id=?", (bdir, pid))
