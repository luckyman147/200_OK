"""Local backend relay for shared project streams, modifier lock enforcement, and stage team notes."""
from __future__ import annotations
import base64
from typing import Optional
from fastapi import HTTPException
from . import db, remote, stream_snap


def _ok(r):
    if r.status_code >= 400:
        detail = remote._detail(r)
        if r.status_code == 404 and detail == "Not Found":
            detail = "Hosted team server is missing this route (needs backend redeploy)."
        raise remote.RemoteError(r.status_code, detail)
    return r.json() if r.content else {}


def link_for(pid: str) -> Optional[dict]:
    p = db.one("SELECT stream_id, synced_version FROM projects WHERE id=?", (pid,))
    if not p or not p.get("stream_id"):
        return None
    return {"stream_id": p["stream_id"], "synced_version": p.get("synced_version") or 1}


def get_stream_state(pid: str) -> Optional[dict]:
    lk = link_for(pid)
    if not lk:
        return None
    st = _ok(remote.request("GET", f"/team/streams/{lk['stream_id']}"))
    uid = remote.saved_user_id()
    st["synced_version"] = lk["synced_version"]
    st["can_modify"] = bool(uid and st.get("modifier_user_id") == uid)
    return st


def require_modifier(pid: str) -> None:
    """Block local AI/edit actions with 403 when a shared project has another active Modifier."""
    lk = link_for(pid)
    if not lk:
        return
    try:
        st = _ok(remote.request("GET", f"/team/streams/{lk['stream_id']}"))
    except remote.RemoteError as e:
        raise HTTPException(e.status, e.detail)
    uid = remote.saved_user_id()
    if not uid or st.get("modifier_user_id") != uid:
        raise HTTPException(403, "Only the active project Modifier can run or modify this step. Send a note instead.")


def promote(pid: str, workspace_id: str) -> dict:
    p = db.one("SELECT name, build_dir FROM projects WHERE id=?", (pid,))
    snap = stream_snap.project_snapshot(pid)
    raw, manifest = stream_snap.pack_build_dir(p.get("build_dir"))
    body = {"project_ref": pid, "name": p["name"], "snapshot": snap,
            "code_zip_b64": base64.b64encode(raw).decode("ascii") if raw else None, "code_manifest": manifest}
    st = _ok(remote.request("POST", f"/team/workspaces/{workspace_id}/streams", json_body=body))
    db.x("UPDATE projects SET stream_id=?, synced_version=? WHERE id=?", (st["id"], st["head_version"], pid))
    return get_stream_state(pid)


def push(pid: str, stage: str = "update", summary: str = "") -> dict:
    lk = link_for(pid)
    if not lk:
        raise ValueError("Project is not shared to a team stream")
    p = db.one("SELECT build_dir FROM projects WHERE id=?", (pid,))
    snap = stream_snap.project_snapshot(pid)
    raw, manifest = stream_snap.pack_build_dir(p.get("build_dir"))
    body = {"base_version": lk["synced_version"], "stage": stage, "summary": summary or f"Updated {stage}",
            "snapshot": snap, "code_zip_b64": base64.b64encode(raw).decode("ascii") if raw else None, "code_manifest": manifest}
    res = _ok(remote.request("POST", f"/team/streams/{lk['stream_id']}/revisions", json_body=body))
    db.x("UPDATE projects SET synced_version=? WHERE id=?", (res["version"], pid))
    return res


def pull(pid: str, stream_id: Optional[str] = None) -> dict:
    sid = stream_id or (link_for(pid) or {}).get("stream_id")
    if not sid:
        raise ValueError("No stream_id linked")
    st = _ok(remote.request("GET", f"/team/streams/{sid}"))
    ver = st["head_version"]
    rev = _ok(remote.request("GET", f"/team/streams/{sid}/revisions/{ver}"))
    code_r = remote.request("GET", f"/team/streams/{sid}/revisions/{ver}/code")
    raw = code_r.content if code_r.status_code == 200 and code_r.content else None
    stream_snap.apply_snapshot(pid, rev.get("snapshot") or {}, raw)
    db.x("UPDATE projects SET stream_id=?, synced_version=? WHERE id=?", (sid, ver, pid))
    return get_stream_state(pid)


def handoff_modifier(pid: str, target_user_id: str) -> dict:
    """Auto-push current Modifier's latest state + code before transferring Modifier control."""
    st = get_stream_state(pid)
    if not st:
        raise ValueError("Project is not shared to a team stream")
    if st.get("can_modify"):
        push(pid, stage=st.get("status") or "handoff", summary="Auto-saved on modifier handoff")
    _ok(remote.request("PUT", f"/team/streams/{st['id']}/modifier", json_body={"modifier_user_id": target_user_id}))
    return get_stream_state(pid)


def fetch_stage_notes(pid: str, stage: str, note_ids: Optional[list[str]] = None) -> list[dict]:
    lk = link_for(pid)
    if not lk:
        return []
    try:
        rows = _ok(remote.request("GET", f"/team/streams/{lk['stream_id']}/notes?stage={stage}"))
    except Exception:
        return []
    if note_ids is None:
        return [r for r in rows if r.get("status") == "open"]
    wanted = set(note_ids)
    return [r for r in rows if r.get("id") in wanted]


def send_stage_note(pid: str, stage: str, target_ref: str, text: str) -> dict:
    lk = link_for(pid)
    if not lk:
        raise ValueError("Project is not shared to a team stream")
    return _ok(remote.request("POST", f"/team/streams/{lk['stream_id']}/notes",
                              json_body={"stage": stage, "target_ref": target_ref, "text": text}))


def mark_notes_applied(pid: str, note_ids: list[str], version: int = 0) -> None:
    lk = link_for(pid)
    if not lk or not note_ids:
        return
    try:
        _ok(remote.request("POST", f"/team/streams/{lk['stream_id']}/notes/apply",
                           json_body={"note_ids": note_ids, "applied_version": version or lk["synced_version"]}))
    except Exception:
        pass
