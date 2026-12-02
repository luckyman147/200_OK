"""Tests for shared project versioning, stage-targeted AI notes, code archiving, and single-modifier governance."""
import json
import os
import sys
import tempfile
import uuid
from pathlib import Path

_tmp = tempfile.mkdtemp(prefix="council-teamver-")
os.environ["COUNCIL_DATA"] = _tmp
os.environ["COUNCIL_TOKEN"] = "t0k"
os.environ["COUNCIL_NO_WARMUP"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import db, pipeline, planshare, remote  # noqa: E402
from app.main import app  # noqa: E402
from app.team import service, versioning  # noqa: E402
from app.team.service import TeamError  # noqa: E402

from .fakes import FakeHttp  # noqa: E402

AUTH = {"Authorization": "Bearer t0k"}


@pytest.fixture(autouse=True)
def _fresh():
    db.init()
    yield


def test_code_archive_pack_unpack_and_diff(tmp_path):
    src = tmp_path / "src_proj"
    (src / "app").mkdir(parents=True)
    (src / "node_modules" / "pkg").mkdir(parents=True)
    (src / "app" / "main.py").write_text("print('v1')\n", encoding="utf-8")
    (src / "README.md").write_text("# Demo\n", encoding="utf-8")
    (src / "node_modules" / "pkg" / "index.js").write_text("ignored", encoding="utf-8")

    blob, manifest = planshare.pack_build_dir(str(src))
    assert "app/main.py" in manifest
    assert "README.md" in manifest
    assert not any("node_modules" in k for k in manifest)

    dst = tmp_path / "dst_proj"
    planshare.unpack_build_dir(blob, str(dst))
    assert (dst / "app" / "main.py").read_text(encoding="utf-8") == "print('v1')\n"
    assert not (dst / "node_modules").exists()

    # File + section diff
    rev_a = {
        "version": 1,
        "snapshot": {"description": "Old", "plan": {"features": [{"title": "Auth"}]}},
        "code_manifest": manifest,
    }
    manifest_b = dict(manifest)
    manifest_b["app/main.py"] = {"sha256": "different", "size": 20}
    manifest_b["app/new.py"] = {"sha256": "new", "size": 10}
    del manifest_b["README.md"]
    rev_b = {
        "version": 2,
        "snapshot": {"description": "New", "plan": {"features": [{"title": "Auth"}, {"title": "Sync"}]}},
        "code_manifest": manifest_b,
    }
    diff = versioning.compute_diff(rev_a, rev_b)
    assert "app/new.py" in diff["files"]["added"]
    assert "app/main.py" in diff["files"]["modified"]
    assert "README.md" in diff["files"]["removed"]
    assert "description" in diff["sections_changed"]
    assert "plan.features" in diff["sections_changed"]


def test_selective_note_injection_and_modifier_guard(monkeypatch, tmp_path):
    notes = [
        {"id": "n1", "stage": "research", "author": "bob@x.io", "author_role": "Backend", "target_ref": "", "text": "Exclude Firebase", "status": "open"},
        {"id": "n2", "stage": "research", "author": "lina@x.io", "author_role": "UX", "target_ref": "InfiniTime", "text": "Focus on BLE GATT", "status": "open"},
    ]
    with TestClient(app) as c:
        pr = c.post("/projects", headers=AUTH, json={"description": "Smartwatch BLE companion app.", "hours": 6}).json()
        pid = pr["id"]
        db.x("UPDATE projects SET stream_id=?, synced_version=? WHERE id=?", ("st-1", 1, pid))

        # Mock remote stream state: User B is modifier, User A is commenter -> AI actions blocked (403)
        monkeypatch.setattr(remote, "saved_user_id", lambda: "user-a")
        monkeypatch.setattr(remote, "_account", {"id": "user-a"})
        stream_state = {
            "id": "st-1",
            "workspace_id": "ws-1",
            "owner_id": "user-a",
            "modifier_user_id": "user-b",
            "head_version": 1,
            "roles": {"user-a": "backend", "user-b": "lead"},
            "notes": notes,
            "revisions": [],
        }

        def fake_req(method, path, json_body=None, **kw):
            if method == "GET" and path == "/team/streams/st-1":
                return httpx.Response(200, json=stream_state)
            if method == "GET" and path.startswith("/team/streams/st-1/notes"):
                return httpx.Response(200, json=notes)
            if method == "PUT" and path == "/team/streams/st-1/modifier":
                stream_state["modifier_user_id"] = json_body["modifier_user_id"]
                return httpx.Response(200, json=stream_state)
            if method == "POST" and path == "/team/streams/st-1/revisions":
                stream_state["head_version"] += 1
                return httpx.Response(200, json={"version": stream_state["head_version"]})
            return httpx.Response(200, json={})

        monkeypatch.setattr(remote, "request", fake_req)

        blocked = c.post(f"/projects/{pid}/research", headers=AUTH, json={})
        assert blocked.status_code == 403
        blocked_brief = c.patch(f"/projects/{pid}/brief", headers=AUTH, json={"hours": 4})
        assert blocked_brief.status_code == 403

        # Only selected note_ids ("n2") are included in AI prompt block
        prompt_text = pipeline._team_notes_block(pid, "research", ["n2"])
        assert "Focus on BLE GATT" in prompt_text
        assert "Exclude Firebase" not in prompt_text

        # Set modifier back to user-a -> auto-push happens and user-a is no longer blocked
        stream_state["modifier_user_id"] = "user-a"
        ho = c.post(f"/projects/{pid}/stream/modifier", headers=AUTH, json={"modifier_user_id": "user-b"})
        assert ho.status_code == 200
        assert stream_state["head_version"] == 2
        assert stream_state["modifier_user_id"] == "user-b"


@pytest.fixture
def conn():
    from app.team import db as tdb
    try:
        c = tdb.connect()
    except Exception as e:
        pytest.skip(f"database not available: {e}")
    yield c
    c.rollback()
    c.close()


def test_postgres_stream_versioning_notes_and_handoff(conn):
    u1, u2 = str(uuid.uuid4()), str(uuid.uuid4())
    for uid, em in ((u1, "alice-v@x.io"), (u2, "bob-v@x.io")):
        conn.execute("INSERT INTO auth.users(id, email) VALUES (%s, %s) ON CONFLICT (id) DO NOTHING", (uid, em))
        service.register_device(conn, uid, "A" * 44, f"fp-{uid[:6]}", "dev")
    ws = service.create_workspace(conn, u1, "V-Team")["id"]
    inv = service.create_invite(conn, u1, ws, u2, "member")["id"]
    service.respond_to_invite(conn, u2, inv, True)

    st = versioning.create_stream(conn, u1, ws, "p1", "SmartWatch", {"description": "v1"}, None, {})
    sid = st["id"]
    assert st["modifier_user_id"] == u1 and st["head_version"] == 1

    # Commenter (u2) cannot commit, only send stage notes
    with pytest.raises(TeamError) as e:
        versioning.commit_revision(conn, u2, sid, 1, "council", "hijack", {"description": "v2"})
    assert e.value.status == 403

    n1 = versioning.add_stage_note(conn, u2, sid, "research", "InfiniTime", "Check BLE GATT")
    assert n1["stage"] == "research" and n1["status"] == "open"

    # Owner transfers modifier to u2; u2 commits v2 and marks n1 applied
    st2 = versioning.set_modifier(conn, u1, sid, u2)
    assert st2["modifier_user_id"] == u2
    rev2 = versioning.commit_revision(conn, u2, sid, 1, "research", "Applied BLE note", {"description": "v2"})
    assert rev2["version"] == 2
    versioning.mark_notes_applied(conn, u2, sid, [n1["id"]], 2)
    notes = versioning.list_stage_notes(conn, u1, sid, "research")
    assert notes[0]["status"] == "applied" and notes[0]["applied_version"] == 2
