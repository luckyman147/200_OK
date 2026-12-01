import copy
import os
import sys
import tempfile
from pathlib import Path

_tmp = tempfile.mkdtemp(prefix="council-comments-test-")
os.environ["COUNCIL_DATA"] = _tmp
os.environ["COUNCIL_TOKEN"] = "t0k"
os.environ["COUNCIL_NO_WARMUP"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import db, pipeline  # noqa: E402
from app.main import app  # noqa: E402
from app.schema import ChatReply, Plan  # noqa: E402
from tests.test_spec import FULL  # noqa: E402

AUTH = {"Authorization": "Bearer t0k"}


class FakeProv:
    id = "claude"


@pytest.fixture
def session(monkeypatch):
    db.init()
    monkeypatch.setattr(pipeline, "_provider_for", lambda p: FakeProv())
    with TestClient(app) as c:
        pid = c.post("/projects", json={"description": "Help farmers sell directly to buyers", "hours": 24}, headers=AUTH).json()["id"]
        pipeline.add_plan_version(pid, Plan(**FULL), "council")
        yield c, pid


def _add(c, pid, **body):
    return c.post(f"/projects/{pid}/plan/comments", json=body, headers=AUTH)


def test_comments_pin_to_text_or_to_a_section(session):
    c, pid = session
    r = _add(c, pid, path="/requirements/functional/0/text", quote="by SMS", text="Also by voice call").json()["comments"]
    assert r[0]["section"] == "requirements" and r[0]["quote"] == "by SMS" and r[0]["status"] == "open" and r[0]["version"] == 1
    r = _add(c, pid, path="/stack", text="Why not Node?").json()["comments"]
    assert r[1]["section"] == "stack" and r[1]["quote"] == ""  # a whole section, no selected text
    r = _add(c, pid, path="/pitch", quote="Sell by text.", text="Too vague").json()["comments"]
    assert r[2]["section"] == "overview"
    st = c.get(f"/projects/{pid}", headers=AUTH).json()
    assert [x["id"] for x in st["comments"]] == [x["id"] for x in r]


def test_bad_comments_are_refused(session):
    c, pid = session
    assert _add(c, pid, path="/pitch", text="  ").status_code == 400
    assert _add(c, pid, path="pitch", text="x").status_code == 400
    assert c.post("/projects/nope/plan/comments", json={"text": "x"}, headers=AUTH).status_code == 404
    other = c.post("/projects", json={"description": "Help farmers sell directly to buyers"}, headers=AUTH).json()["id"]
    assert _add(c, other, path="/pitch", text="x").status_code == 400  # no plan yet


def test_edit_resolve_and_delete(session):
    c, pid = session
    cid = _add(c, pid, path="/pitch", text="first").json()["comments"][0]["id"]
    r = c.patch(f"/projects/{pid}/plan/comments/{cid}", json={"text": "better"}, headers=AUTH).json()["comments"]
    assert r[0]["text"] == "better"
    r = c.patch(f"/projects/{pid}/plan/comments/{cid}", json={"status": "resolved"}, headers=AUTH).json()["comments"]
    assert r[0]["status"] == "resolved"
    assert c.patch(f"/projects/{pid}/plan/comments/{cid}", json={"status": "weird"}, headers=AUTH).status_code == 400
    assert c.patch(f"/projects/{pid}/plan/comments/999", json={"text": "x"}, headers=AUTH).status_code == 404
    assert c.delete(f"/projects/{pid}/plan/comments/{cid}", headers=AUTH).json()["comments"] == []


def test_applying_comments_makes_one_edit_and_resolves_them(session, monkeypatch):
    c, pid = session
    a = _add(c, pid, path="/requirements/functional/0/text", quote="by SMS", text="Also by voice call").json()["comments"][0]["id"]
    b = _add(c, pid, path="/stack/backend", text="Use Node").json()["comments"][1]["id"]
    kept = _add(c, pid, path="/pitch", text="Not now").json()["comments"][2]["id"]
    seen = []

    def chat(run, label, prov, prompt, **kw):
        seen.append(prompt)
        edited = copy.deepcopy(FULL)
        edited["requirements"]["functional"][0]["text"] = "Order by SMS or voice call"
        edited["stack"]["backend"] = "Node + Express"
        return ChatReply(reply="Added voice and moved to Node.", plan=Plan(**edited))

    monkeypatch.setattr(pipeline, "ask", chat)
    r = c.post(f"/projects/{pid}/plan/comments/apply", json={"ids": [a, b]}, headers=AUTH).json()
    p = seen[0]
    assert 'Location: /requirements/functional/0/text. Selected text: "by SMS". Comment: Also by voice call' in p
    assert "Location: /stack/backend. Comment: Use Node" in p and "Not now" not in p  # only the chosen comments
    assert r["changed"] and r["resolved"] == [a, b] and set(r["changed_sections"]) == {"requirements", "architecture"}
    status = {x["id"]: x["status"] for x in r["comments"]}
    assert status == {a: "resolved", b: "resolved", kept: "open"}
    st = c.get(f"/projects/{pid}", headers=AUTH).json()
    assert st["versions"][0]["source"] == "comments" and st["versions"][0]["summary"] == "Added voice and moved to Node."
    assert st["chat"][-2]["text"].startswith("Comments: Also by voice call | Use Node")  # the chat shows the comments, not the long prompt
    assert [x["resolved_version"] for x in st["comments"] if x["id"] == a] == [st["versions"][0]["version"]]


def test_comments_stay_open_when_the_edit_changed_nothing(session, monkeypatch):
    c, pid = session
    cid = _add(c, pid, path="/pitch", text="Make it shorter").json()["comments"][0]["id"]
    monkeypatch.setattr(pipeline, "ask", lambda *a, **k: ChatReply(reply="I could not do that.", plan=Plan(**FULL)))
    r = c.post(f"/projects/{pid}/plan/comments/apply", headers=AUTH).json()
    assert r["changed"] is False and r["resolved"] == [] and r["comments"][0]["status"] == "open"
    assert c.post(f"/projects/{pid}/plan/comments/apply", json={"ids": [999]}, headers=AUTH).status_code == 400  # nothing matches


def test_nothing_to_apply_and_approved_plans_are_read_only(session):
    c, pid = session
    assert c.post(f"/projects/{pid}/plan/comments/apply", headers=AUTH).status_code == 400
    cid = _add(c, pid, path="/pitch", text="x").json()["comments"][0]["id"]
    c.post(f"/projects/{pid}/approve", json={"force": True}, headers=AUTH)
    assert _add(c, pid, path="/pitch", text="late").status_code == 400
    assert c.post(f"/projects/{pid}/plan/comments/apply", headers=AUTH).status_code == 400
    assert c.get(f"/projects/{pid}", headers=AUTH).json()["comments"][0]["id"] == cid  # still readable


def test_comments_are_deleted_with_the_session(session):
    c, pid = session
    _add(c, pid, path="/pitch", text="x")
    c.delete(f"/projects/{pid}", headers=AUTH)
    assert not db.q("SELECT 1 FROM plan_comments WHERE project_id=?", (pid,))
