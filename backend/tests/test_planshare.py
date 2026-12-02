"""Local side of plan sharing: publish a plan version, list the shares, and import team notes as plan comments.
The team server is replaced by a small fake that records every call."""
import os
import sqlite3
import tempfile
import uuid

os.environ["COUNCIL_DATA"] = tempfile.mkdtemp(prefix="council-share-test-")   # before the app is imported
os.environ["COUNCIL_TOKEN"] = "t0k"
os.environ["COUNCIL_NO_WARMUP"] = "1"

import httpx  # noqa: E402
import pytest  # noqa: E402

from app import comments, db, pipeline, planshare, remote  # noqa: E402
from app.schema import Plan  # noqa: E402

PLAN = {"name": "Souq Bled", "pitch": "Sell by text.", "features": [{"title": "SMS orders", "priority": "must"}]}


class FakeServer:
    """Stands in for remote.request: routes the team API calls the local code makes."""

    def __init__(self):
        self.calls = []          # (method, path, json)
        self.notes = {}          # shared_id -> list of server notes not yet marked imported
        self.mark_status = 200   # set to 502 to simulate the server being unreachable while marking
        self.plans = {}          # (workspace, version) -> shared id
        self.fail_unimported = {}  # shared id -> HTTP status the server answers with when its notes are fetched

    def __call__(self, method, path, *, json_body=None, params=None, content=None, content_type=None):
        self.calls.append((method, path, json_body))
        if method == "POST" and path.endswith("/plans"):
            ws, ver = path.split("/")[3], json_body["version"]
            existing = (ws, ver) in self.plans
            sid = self.plans.setdefault((ws, ver), f"shared-{ws}-{ver}")
            return httpx.Response(200, json={"id": sid, "version": ver, "existing": existing})
        if method == "POST" and path == "/team/plans/summary":
            return httpx.Response(200, json={i: {"notes": len(self.notes.get(i, [])), "new_notes": len(self.notes.get(i, [])), "status": "open"}
                                             for i in json_body["ids"]})
        if method == "GET" and path.endswith("/notes/unimported"):
            sid = path.split("/")[3]
            if sid in self.fail_unimported:
                return httpx.Response(self.fail_unimported[sid], json={"detail": "Plan not found"})
            return httpx.Response(200, json=self.notes.get(sid, []))
        if method == "POST" and path.endswith("/notes/mark-imported"):
            if self.mark_status == 200:
                sid = path.split("/")[3]
                self.notes[sid] = [n for n in self.notes.get(sid, []) if n["id"] not in json_body["note_ids"]]
            return httpx.Response(self.mark_status, json={"updated": len(json_body["note_ids"])} if self.mark_status == 200 else {"detail": "down"})
        return httpx.Response(404, json={"detail": "no such route in the fake"})

    def of(self, suffix):
        return [c for c in self.calls if c[1].endswith(suffix)]


@pytest.fixture
def server(home, monkeypatch):
    fake = FakeServer()
    monkeypatch.setattr(planshare.remote, "request", fake)
    return fake


def make_project(versions=1, status="planned"):
    pid = uuid.uuid4().hex[:10]
    db.x("INSERT INTO projects(id,name,description,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
         (pid, "Souq Bled", "d", status, db.now(), db.now()))
    for i in range(versions):
        pipeline.add_plan_version(pid, Plan.model_validate(PLAN), "council", summary=f"round {i + 1}")
    return pid


def note(i, author="sarah@x.io", path="/features", text="what does SMS cost?"):
    return {"id": f"n{i}", "author_id": "u1", "author": author, "path": path, "text": text, "created_at": "2026-12-01T10:00:00",
            "edited_at": None, "imported": False, "mine": False}


def shares_rows(pid):
    return db.q("SELECT * FROM plan_shares WHERE project_id=?", (pid,))


def test_share_sends_only_plan_fields_and_records_the_share(server):
    pid = make_project(versions=2)
    res = planshare.share(pid, "ws-1", None)
    assert res == {"shared_id": "shared-ws-1-2", "version": 2, "workspace_id": "ws-1", "existing": False}   # latest version
    method, path, body = server.of("/plans")[0]
    assert path == "/team/workspaces/ws-1/plans"
    assert set(body) == {"project_ref", "name", "version", "summary", "plan"}        # nothing else leaves the computer
    assert body["project_ref"] == pid and body["name"] == "Souq Bled" and body["summary"] == "round 2"
    assert body["plan"]["features"][0]["title"] == "SMS orders"
    assert len(shares_rows(pid)) == 1
    again = planshare.share(pid, "ws-1", None)
    assert again["existing"] is True and len(shares_rows(pid)) == 1                 # no duplicate record
    assert planshare.share(pid, "ws-1", 1)["version"] == 1                          # an older version can be shared too
    assert len(shares_rows(pid)) == 2


def test_share_needs_a_plan_and_a_real_version(server):
    pid = make_project(versions=0)
    with pytest.raises(ValueError, match="no plan yet"):
        planshare.share(pid, "ws-1", None)
    pid = make_project(versions=1)
    with pytest.raises(ValueError, match="Version not found"):
        planshare.share(pid, "ws-1", 9)
    assert server.calls == []                                                       # nothing was sent


def test_import_creates_labelled_comments_once(server):
    pid = make_project(versions=3)
    sid = planshare.share(pid, "ws-1", 3)["shared_id"]
    server.notes[sid] = [note(1), note(2, author="bob@x.io", path="", text="general thought")]
    assert planshare.import_notes(pid)["imported"] == 2
    got = {c["text"]: c for c in comments.list_comments(pid)}
    assert set(got) == {"sarah (v3, Features): what does SMS cost?", "bob (v3): general thought"}
    assert got["sarah (v3, Features): what does SMS cost?"]["path"] == "/features"
    assert got["bob (v3): general thought"]["path"] == "" and all(c["status"] == "open" for c in got.values())
    assert server.of("/notes/mark-imported")[0][2] == {"note_ids": ["n1", "n2"]}
    assert planshare.import_notes(pid)["imported"] == 0                             # the server has nothing new now
    assert len(comments.list_comments(pid)) == 2


def test_import_survives_a_failed_marking(server):
    pid = make_project(versions=1)
    sid = planshare.share(pid, "ws-1", 1)["shared_id"]
    server.notes[sid] = [note(1), note(2, path="")]
    server.mark_status = 502                                                        # the server is asleep when we mark
    assert planshare.import_notes(pid)["imported"] == 2
    assert len(comments.list_comments(pid)) == 2
    assert planshare.import_notes(pid)["imported"] == 0                             # still listed by the server, not duplicated
    assert len(comments.list_comments(pid)) == 2
    assert len(server.of("/notes/mark-imported")) == 2                              # and the marking was tried again
    server.mark_status = 200
    planshare.import_notes(pid)
    assert server.notes[sid] == [] and len(comments.list_comments(pid)) == 2


def test_import_into_an_approved_plan_marks_nothing(server):
    pid = make_project(versions=1)
    sid = planshare.share(pid, "ws-1", 1)["shared_id"]
    server.notes[sid] = [note(1)]
    db.x("UPDATE projects SET status='approved' WHERE id=?", (pid,))
    with pytest.raises(ValueError, match="plan is approved"):
        planshare.import_notes(pid)
    assert comments.list_comments(pid) == [] and server.of("/notes/mark-imported") == []
    assert db.q("SELECT * FROM imported_notes") == []
    assert server.notes[sid] == [note(1)]


def test_import_with_nothing_to_import(server):
    pid = make_project(versions=1)
    assert planshare.import_notes(pid) == {"imported": 0} and server.calls == []    # never shared: no server calls at all
    sid = planshare.share(pid, "ws-1", 1)["shared_id"]
    server.notes[sid] = []
    assert planshare.import_notes(pid) == {"imported": 0} and comments.list_comments(pid) == []


def test_long_note_with_its_prefix_fits_the_comment_limit(server):
    pid = make_project(versions=1)
    sid = planshare.share(pid, "ws-1", 1)["shared_id"]
    long_text = "z" * 1800
    server.notes[sid] = [note(1, author="x" * 70 + "@x.io", text=long_text)]
    planshare.import_notes(pid)
    text = comments.list_comments(pid)[0]["text"]
    assert text.endswith(long_text) and len(text) <= 2000                           # nothing of the team's note is cut off
    assert text.startswith("x" * 40 + " (v1, Features): ")


def test_list_shares_has_counts_and_survives_an_unreachable_server(server, monkeypatch):
    pid = make_project(versions=2)
    s1 = planshare.share(pid, "ws-1", 1)["shared_id"]
    s2 = planshare.share(pid, "ws-1", 2)["shared_id"]
    server.notes[s2] = [note(1), note(2)]
    rows = planshare.list_shares(pid)
    assert [r["version"] for r in rows] == [2, 1] and rows[0]["notes"] == 2 and rows[0]["new_notes"] == 2 and rows[1]["notes"] == 0
    assert rows[0]["shared_id"] == s2 and rows[0]["workspace_id"] == "ws-1" and rows[0]["status"] == "open"
    monkeypatch.setattr(planshare.remote, "request", lambda *a, **k: (_ for _ in ()).throw(remote.RemoteError(502, "down")))
    offline = planshare.list_shares(pid)
    assert [r["shared_id"] for r in offline] == [s2, s1] and offline[0]["notes"] is None   # local rows still show


def test_endpoints_share_list_and_import(server):
    from fastapi.testclient import TestClient
    from app.main import TOKEN, app
    c = TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"})
    pid = make_project(versions=1)
    r = c.post(f"/projects/{pid}/plan/share", json={"workspace_id": "ws-1"})
    assert r.status_code == 200 and r.json()["version"] == 1
    sid = r.json()["shared_id"]
    server.notes[sid] = [note(1)]
    assert c.get(f"/projects/{pid}/plan/shares").json()[0]["notes"] == 1
    done = c.post(f"/projects/{pid}/plan/shares/import-notes").json()
    assert done["imported"] == 1 and done["comments"][0]["text"].startswith("sarah (v1, Features): ")
    assert c.post("/projects/nope/plan/share", json={"workspace_id": "ws-1"}).status_code == 404
    empty = make_project(versions=0)
    assert c.post(f"/projects/{empty}/plan/share", json={"workspace_id": "ws-1"}).status_code == 400


def test_endpoint_passes_the_team_servers_error_through(home, monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import TOKEN, app
    monkeypatch.setattr(planshare.remote, "request", lambda *a, **k: (_ for _ in ()).throw(remote.RemoteError(401, "Not signed in")))
    c = TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"})
    pid = make_project(versions=1)
    r = c.post(f"/projects/{pid}/plan/share", json={"workspace_id": "ws-1"})
    assert r.status_code == 401 and r.json()["detail"] == "Not signed in"


def test_import_skips_a_round_the_owner_can_no_longer_reach(server):
    pid = make_project(versions=2)
    gone = planshare.share(pid, "ws-gone", 1)["shared_id"]              # for example a workspace the owner has since left
    live = planshare.share(pid, "ws-1", 2)["shared_id"]
    server.fail_unimported[gone] = 404
    server.notes[live] = [note(1)]
    assert planshare.import_notes(pid) == {"imported": 1, "skipped": 1}  # the reachable round still imports
    assert [c["text"] for c in comments.list_comments(pid)] == ["sarah (v2, Features): what does SMS cost?"]
    assert [c[1] for c in server.of("/notes/mark-imported")] == [f"/team/plans/{live}/notes/mark-imported"]


def test_import_still_fails_on_a_real_server_error(server):
    pid = make_project(versions=1)
    sid = planshare.share(pid, "ws-1", 1)["shared_id"]
    server.fail_unimported[sid] = 502                                    # asleep or broken is not the same as gone
    with pytest.raises(remote.RemoteError):
        planshare.import_notes(pid)
    assert comments.list_comments(pid) == []


def test_a_failed_record_leaves_no_comment_behind(home):
    pid = make_project(versions=1)
    with pytest.raises(sqlite3.OperationalError):                        # the comment and its imported record are one transaction
        comments.create(pid, "/features", "", "a comment", also=[("INSERT INTO no_such_table VALUES (1)", ())])
    assert comments.list_comments(pid) == []
