"""Shared evidence store. Every repository, issue, discussion, community post, idea and note a session collects is
saved once here and given a stable id, so agents read the same material and ideas can cite where they came from."""
from __future__ import annotations

import hashlib
import json
from typing import Any, Callable, Optional

from . import db

KINDS = ("repo", "issue", "discussion", "community", "idea", "text")


def ref_hash(text: str) -> str:
    return hashlib.sha1(text.strip().encode("utf-8")).hexdigest()[:12]


def current_version(pid: str) -> int:
    row = db.one("SELECT challenge_version AS v FROM projects WHERE id=?", (pid,))
    return (row or {}).get("v") or 1


def add(pid: str, kind: str, ref: str, title: str = "", body: str = "", meta: Optional[dict] = None) -> int:
    db.x("INSERT INTO evidence(project_id,kind,ref,title,body,meta,challenge_version,fetched_at) VALUES(?,?,?,?,?,?,?,?)"
         " ON CONFLICT(project_id,kind,ref) DO UPDATE SET title=excluded.title, body=excluded.body, meta=excluded.meta,"
         " challenge_version=excluded.challenge_version, fetched_at=excluded.fetched_at",
         (pid, kind, ref, title[:200], body[:2500], json.dumps(meta or {}), current_version(pid), db.now()))
    return db.one("SELECT id FROM evidence WHERE project_id=? AND kind=? AND ref=?", (pid, kind, ref))["id"]


def _row(r: dict) -> dict:
    try:
        r["meta"] = json.loads(r.get("meta") or "{}")
    except ValueError:
        r["meta"] = {}
    return r


def items(pid: str, kinds: Optional[tuple[str, ...] | list[str]] = None) -> list[dict]:
    rows = db.q("SELECT * FROM evidence WHERE project_id=? ORDER BY id", (pid,))
    return [_row(r) for r in rows if not kinds or r["kind"] in kinds]


def get(pid: str, ids: list[int]) -> list[dict]:
    ids = [i for i in dict.fromkeys(ids) if isinstance(i, int)]
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    return [_row(r) for r in db.q(f"SELECT * FROM evidence WHERE project_id=? AND id IN ({marks}) ORDER BY id", (pid, *ids))]


def add_idea(pid: str, text: str, origin: str = "sources") -> int:
    return add(pid, "idea", ref_hash(text), title=text[:80], body=text, meta={"origin": origin})


def add_text(pid: str, text: str, title: str = "") -> int:
    return add(pid, "text", ref_hash(text), title=title or text[:80], body=text, meta={"origin": "sources"})


def sync_ideas(pid: str, ideas: list[str], origin: str = "brainstorm") -> None:
    """Make the ideas typed in the Brainstorm footer exactly match the idea evidence of that origin."""
    keep = {add_idea(pid, t, origin) for t in ideas}
    for r in items(pid, ["idea"]):
        if r["meta"].get("origin") == origin and r["id"] not in keep:
            db.x("DELETE FROM evidence WHERE id=?", (r["id"],))


def count_inputs(pid: str) -> int:
    """Ideas and pasted descriptions the team has given, not counting repositories."""
    return len(items(pid, ["idea", "text"]))


def render(rows: list[dict], per: int = 500) -> str:
    """Evidence as prompt text. The ids ([E12]) are what agents cite."""
    out = []
    for r in rows:
        src = f" <{r['ref']}>" if r["ref"].startswith("http") else ""
        body = " ".join((r.get("body") or "").split())[:per]
        out.append(f"[E{r['id']}] {r['kind']} {r['title']}{src}: {body}")
    return "\n".join(out) or "(none)"


def signature(pid: str, repos: list[str]) -> str:
    """Changes whenever the inputs of the research report change (repos, ideas, notes, challenge version)."""
    parts = sorted(r.lower() for r in repos)
    parts += sorted(f"{r['kind']}:{r['ref']}" for r in items(pid, ["idea", "text"]))
    parts.append(f"v{current_version(pid)}")
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:16]


# ---------------------------------------------------------------- caches and checkpoints
def cached(key: str, fn: Callable[[], Any], ttl: float = 86400, skip_empty: bool = True) -> Any:
    """Share a fetch between sessions through research_cache. Failures are never cached."""
    use = db.get_settings().get("use_cache", True)
    k = "ev|" + key
    if use:
        hit = db.one("SELECT payload, created_at FROM research_cache WHERE key=?", (k,))
        if hit and db.now() - (hit["created_at"] or 0) < ttl:
            try:
                return json.loads(hit["payload"])
            except ValueError:
                pass
    val = fn()
    if use and (val or not skip_empty):
        db.x("INSERT OR REPLACE INTO research_cache(key,payload,created_at) VALUES(?,?,?)", (k, json.dumps(val), db.now()))
    return val


def ckpt_get(pid: str, key: str) -> Optional[Any]:
    """A saved stage result, only if it was made for the current challenge version."""
    row = db.one("SELECT data, challenge_version FROM checkpoints WHERE project_id=? AND key=?", (pid, key))
    if not row or (row["challenge_version"] or 1) != current_version(pid):
        return None
    try:
        return json.loads(row["data"])
    except ValueError:
        return None


def ckpt_set(pid: str, key: str, data: Any) -> None:
    db.x("INSERT OR REPLACE INTO checkpoints(project_id,key,challenge_version,data,created_at) VALUES(?,?,?,?,?)",
         (pid, key, current_version(pid), json.dumps(data), db.now()))
