import copy
import os
import sys
import tempfile
from pathlib import Path

_tmp = tempfile.mkdtemp(prefix="council-changes-test-")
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


def test_a_chat_edit_reports_what_changed_and_what_it_affects(session, monkeypatch):
    c, pid = session
    edited = copy.deepcopy(FULL)
    edited["stack"]["backend"] = "Node + Express"
    edited["api"][0]["path"] = "/webhook/sms"
    monkeypatch.setattr(pipeline, "ask", lambda *a, **k: ChatReply(reply="Moved the backend to Node.", plan=Plan(**edited)))
    r = c.post(f"/projects/{pid}/plan/chat", json={"message": "use node"}, headers=AUTH).json()
    assert r["changed"] and set(r["changed_sections"]) == {"architecture", "api"}
    assert r["affected"] == ["database", "milestones", "testing", "file_tree"]  # downstream of what changed, not the changes themselves
    st = c.get(f"/projects/{pid}", headers=AUTH).json()
    assert st["versions"][0]["summary"] == "Moved the backend to Node." and st["versions"][0]["source"] == "chat"


def test_compare_versions_gives_readable_labels(session, monkeypatch):
    c, pid = session
    edited = copy.deepcopy(FULL)
    edited["requirements"]["functional"][0]["text"] = "Order by SMS or voice call"
    edited["milestones"].append({"title": "Voice", "hours": 3})
    v2 = pipeline.add_plan_version(pid, Plan(**edited), "chat", [], summary="voice")
    d = c.get(f"/projects/{pid}/plan/diff", params={"a": 1, "b": v2}, headers=AUTH).json()
    by_path = {x["path"]: x for x in d["changes"]}
    ch = by_path["/requirements/functional/0/text"]
    assert ch["label"] == "requirements > functional > 1 > text" and ch["old"] == "Order by SMS" and ch["new"] == "Order by SMS or voice call"
    assert by_path["/milestones/1"]["op"] == "add" and by_path["/milestones/1"]["section"] == "milestones"
    assert set(d["sections"]) == {"requirements", "milestones"} and "stories" in d["affected"]
    assert c.get(f"/projects/{pid}/plan/diff", params={"a": 1, "b": 99}, headers=AUTH).status_code == 404


def test_regenerate_rewrites_only_the_named_sections_in_dependency_order(session, monkeypatch):
    c, pid = session
    seen = []

    def fake(run, label, prov, prompt, **kw):
        seen.append(label)
        model = kw["model"]
        if "api" in model.model_fields:
            return model(api=[{"method": "POST", "path": "/webhook/sms", "purpose": "receive"}])
        if "testing" in model.model_fields:
            return model(testing={"strategy": "jest for the API", "cases": ["webhook replies"]})
        raise AssertionError(label)

    monkeypatch.setattr(pipeline, "ask", fake)
    r = c.post(f"/projects/{pid}/plan/regenerate", json={"sections": ["testing", "api"]}, headers=AUTH).json()
    assert seen == ["Regenerate api", "Regenerate testing"]  # dependency order, one small call each
    assert r["plan"]["api"][0]["path"] == "/webhook/sms" and r["plan"]["testing"]["strategy"] == "jest for the API"
    assert r["plan"]["requirements"] == Plan(**FULL).model_dump()["requirements"] and r["plan"]["stories"][0]["id"] == "US1"  # the rest is untouched
    assert {op["path"].split("/")[1] for op in r["patch"]} == {"api", "testing"}
    st = c.get(f"/projects/{pid}", headers=AUTH).json()
    assert st["versions"][0]["source"] == "regen" and st["versions"][0]["summary"] == "Updated: API, Testing"
    assert c.post(f"/projects/{pid}/plan/regenerate", json={"sections": ["nope"]}, headers=AUTH).status_code == 400
    assert c.post(f"/projects/{pid}/plan/regenerate", json={"sections": []}, headers=AUTH).status_code == 400


def test_regenerate_is_refused_on_an_approved_plan(session):
    c, pid = session
    c.post(f"/projects/{pid}/approve", json={"force": True}, headers=AUTH)
    r = c.post(f"/projects/{pid}/plan/regenerate", json={"sections": ["api"]}, headers=AUTH)
    assert r.status_code == 400 and "approved" in r.json()["detail"]


# ------------------------------------------------------------------ comments sent with a prompt, retries, stop
def test_comments_sent_with_a_prompt_are_described_and_resolved_when_the_plan_changes(session, monkeypatch):
    c, pid = session
    a = c.post(f"/projects/{pid}/plan/comments", json={"path": "/requirements/functional/0/text", "quote": "by SMS", "text": "x"}, headers=AUTH).json()["comments"][0]["id"]
    b = c.post(f"/projects/{pid}/plan/comments", json={"path": "/stack", "text": "y"}, headers=AUTH).json()["comments"][1]["id"]
    seen = []

    def chat(run, label, prov, prompt, **kw):
        seen.append(prompt)
        return ChatReply(reply="ok", plan=Plan(**{**FULL, "pitch": "Sell by text or voice."}))

    monkeypatch.setattr(pipeline, "ask", chat)
    r = c.post(f"/projects/{pid}/plan/chat", json={"message": "“by SMS” → also voice", "comment_ids": [a]}, headers=AUTH).json()
    assert "Location: /requirements/functional/0/text. Selected text: \"by SMS\"." in seen[0] and "/stack" not in seen[0]
    assert r["resolved"] == [a]
    st = {x["id"]: x["status"] for x in c.get(f"/projects/{pid}", headers=AUTH).json()["comments"]}
    assert st == {a: "resolved", b: "open"}
    # the chat log shows what the user typed
    assert c.get(f"/projects/{pid}", headers=AUTH).json()["chat"][-2]["text"] == "“by SMS” → also voice"


def test_an_unchanged_plan_gets_one_firm_retry(session, monkeypatch):
    c, pid = session
    prompts = []

    def chat(run, label, prov, prompt, **kw):
        prompts.append(prompt)
        plan = Plan(**FULL) if len(prompts) == 1 else Plan(**{**FULL, "pitch": "Now it changed."})
        return ChatReply(reply="done", plan=plan)

    monkeypatch.setattr(pipeline, "ask", chat)
    r = c.post(f"/projects/{pid}/plan/chat", json={"message": "change the pitch"}, headers=AUTH).json()
    assert len(prompts) == 2 and "identical to the current plan" in prompts[1] and r["changed"] and r["plan"]["pitch"] == "Now it changed."
    # a request that really cannot change anything is asked about only once more
    prompts.clear()
    monkeypatch.setattr(pipeline, "ask", lambda run, *a, **k: prompts.append(1) or ChatReply(reply="cannot", plan=Plan(**{**FULL, "pitch": "Now it changed."})))
    r = c.post(f"/projects/{pid}/plan/chat", json={"message": "nothing"}, headers=AUTH).json()
    assert len(prompts) == 2 and r["changed"] is False


def test_stopping_a_prompt_cancels_the_call_and_leaves_the_plan_alone(session, monkeypatch):
    import threading
    from app.runner import Cancelled
    c, pid = session
    started = threading.Event()
    outcome = {}

    def slow(run, label, prov, prompt, **kw):
        started.set()
        assert run is not None and run.cancel.wait(10), "Stop must reach the call through the run's cancel flag"
        raise Cancelled("stopped")

    monkeypatch.setattr(pipeline, "ask", slow)

    def work():
        try:
            pipeline.plan_chat(pid, "do a long thing")
        except Cancelled:
            outcome["cancelled"] = True

    t = threading.Thread(target=work)
    t.start()
    assert started.wait(5)
    with pytest.raises(pipeline.PlanBusy):  # a second edit cannot start while one runs
        pipeline.plan_chat(pid, "another")
    assert c.post(f"/projects/{pid}/plan/stop", headers=AUTH).json() == {"stopped": True}
    t.join(10)
    assert outcome == {"cancelled": True}
    assert c.post(f"/projects/{pid}/plan/stop", headers=AUTH).json() == {"stopped": False}  # nothing left to stop
    st = c.get(f"/projects/{pid}", headers=AUTH).json()
    assert len(st["versions"]) == 1 and st["chat"] == []  # no version, no chat message


def test_the_routes_report_stopped_and_busy_as_conflicts(session, monkeypatch):
    from app.runner import Cancelled
    c, pid = session
    monkeypatch.setattr(pipeline, "plan_chat", lambda *a, **k: (_ for _ in ()).throw(Cancelled("stopped")))
    r = c.post(f"/projects/{pid}/plan/chat", json={"message": "x"}, headers=AUTH)
    assert r.status_code == 409 and r.json()["detail"] == "Stopped."
    monkeypatch.setattr(pipeline, "plan_chat", lambda *a, **k: (_ for _ in ()).throw(pipeline.PlanBusy("Something is already running for this project.")))
    assert c.post(f"/projects/{pid}/plan/chat", json={"message": "x"}, headers=AUTH).status_code == 409
    monkeypatch.setattr(pipeline, "regenerate_sections", lambda *a, **k: (_ for _ in ()).throw(Cancelled("stopped")))
    assert c.post(f"/projects/{pid}/plan/regenerate", json={"sections": ["api"]}, headers=AUTH).json()["detail"] == "Stopped."
