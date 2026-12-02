"""Tests for shared project Markdown plan (PROJECT_PLAN.md), signed edits, low-volume diffs, and local sync."""
import os
import sys
import tempfile
from pathlib import Path

_tmp = tempfile.mkdtemp(prefix="council-md-")
os.environ["COUNCIL_DATA"] = _tmp
os.environ["COUNCIL_TOKEN"] = "t0k"
os.environ["COUNCIL_NO_WARMUP"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import db, plan_md, remote  # noqa: E402
from app.main import app  # noqa: E402
from app.team import md_collab  # noqa: E402
from app.team.service import TeamError  # noqa: E402

AUTH = {"Authorization": "Bearer t0k"}


@pytest.fixture(autouse=True)
def _fresh():
    db.init()
    yield


def test_render_signature_has_date_and_no_sha():
    proj = {"name": "SmartWatch", "description": "BLE app", "hours": 6}
    plan = {"name": "SmartWatch", "pitch": "Sync watch data", "features": [{"title": "BLE Sync", "priority": "must"}],
            "stack": {"frontend": "React", "backend": "FastAPI"}, "milestones": [{"title": "MVP", "hours": 3}],
            "risks": [], "file_tree": [{"path": "app/main.py", "purpose": "API"}]}
    md = plan_md.render_project_md(proj, plan)
    signed = plan_md.append_signature(md, 1, "iyed@x.io", "claude", "Initial plan", "2026-12-02 11:50 UTC")
    assert "## Modification Log" in signed
    assert "| v1 | 2026-12-02 11:50 UTC | iyed | claude | Initial plan |" in signed
    assert "sha256" not in signed.lower()


def test_md_collab_low_volume_conflict_and_roles(monkeypatch):
    docs, revs = {}, []
    monkeypatch.setattr(md_collab, "ensure_schema", lambda c: None)
    monkeypatch.setattr(md_collab, "require_member", lambda c, u, w: {"u1": "owner", "u2": "member", "g1": "guest"}.get(u) or (_ for _ in ()).throw(TeamError(404, "Not found")))
    monkeypatch.setattr(md_collab, "_email", lambda c, u: f"{u}@team.io")
    monkeypatch.setattr(md_collab, "_notify_others", lambda *a, **kw: None)
    monkeypatch.setattr(md_collab, "_store_doc", lambda c, d: docs.__setitem__(d["id"], d))
    monkeypatch.setattr(md_collab, "_load_doc", lambda c, did: docs.get(did))
    monkeypatch.setattr(md_collab, "_store_rev", lambda c, r: revs.append(r))

    with pytest.raises(TeamError) as g_err:
        md_collab.create_doc(None, "g1", "ws-1", "p1", "Demo", "# Demo", "claude")
    assert g_err.value.status == 403

    doc = md_collab.create_doc(None, "u1", "ws-1", "p1", "Demo", "# Demo\nLine 1\n", "claude")
    assert doc["current_version"] == 1
    assert "| v1 |" in doc["content_md"]
    assert "diff_text" in revs[0] and "content_md" not in revs[0]

    # Teammate u2 with member edit access commits v2
    updated = md_collab.commit_revision(None, "u2", doc["id"], 1, "# Demo\nLine 1\nLine 2\n", "codex", "Added Line 2")
    assert updated["current_version"] == 2
    assert "Line 2" in revs[1]["diff_text"]

    # Stale base_version raises 409 conflict
    with pytest.raises(TeamError) as c_err:
        md_collab.commit_revision(None, "u1", doc["id"], 1, "# Demo\nOther\n", "gemini", "Conflict")
    assert c_err.value.status == 409


def test_local_md_share_pull_push_endpoints(monkeypatch, tmp_path):
    with TestClient(app) as c:
        pr = c.post("/projects", headers=AUTH, json={"description": "Shared MD demo", "hours": 4}).json()
        pid = pr["id"]
        bdir = tmp_path / "proj"
        bdir.mkdir()
        db.x("UPDATE projects SET build_dir=? WHERE id=?", (str(bdir), pid))

        store = {"id": "doc-1", "workspace_id": "ws-1", "project_ref": pid, "title": "Shared MD demo",
                 "current_version": 1, "content_md": "# Shared MD demo\n", "revisions": []}

        def fake_req(method, path, json_body=None, **kw):
            if method == "POST" and path == "/team/workspaces/ws-1/md":
                store["content_md"] = plan_md.append_signature(json_body["content_md"], 1, "me@x.io", json_body["agent_name"], "Initial share")
                return httpx.Response(200, json=store)
            if method == "GET" and path == "/team/md/doc-1":
                return httpx.Response(200, json=store)
            if method == "POST" and path == "/team/md/doc-1/revisions":
                store["current_version"] += 1
                store["content_md"] = plan_md.append_signature(json_body["content_md"], store["current_version"], "me@x.io", json_body["agent_name"], json_body["summary"])
                return httpx.Response(200, json=store)
            return httpx.Response(200, json={})

        monkeypatch.setattr(remote, "request", fake_req)
        r1 = c.post(f"/projects/{pid}/md/share", headers=AUTH, json={"workspace_id": "ws-1", "agent_name": "claude"})
        assert r1.status_code == 200
        md_file = bdir / "PROJECT_PLAN.md"
        assert md_file.exists() and "| v1 |" in md_file.read_text(encoding="utf-8")

        md_file.write_text(md_file.read_text(encoding="utf-8") + "\n- Agent task\n", encoding="utf-8")
        r2 = c.post(f"/projects/{pid}/md/push", headers=AUTH, json={"agent_name": "codex", "summary": "Added agent task"})
        assert r2.status_code == 200
        assert r2.json()["current_version"] == 2
