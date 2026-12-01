import json
import os
import sys
import tempfile
from pathlib import Path

_tmp = tempfile.mkdtemp(prefix="council-council-test-")
os.environ["COUNCIL_DATA"] = _tmp
os.environ["COUNCIL_TOKEN"] = "t0k"
os.environ["COUNCIL_NO_WARMUP"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import db, pipeline  # noqa: E402
from app.main import app  # noqa: E402
from app.runs import Run  # noqa: E402
from app.schema import Decision, Note, Notes, Plan, Synthesis  # noqa: E402
from tests.test_spec import FULL  # noqa: E402

AUTH = {"Authorization": "Bearer t0k"}
FIVE = ["Product Reviewer", "Technical Reviewer", "Market Reviewer", "Risk Reviewer", "UX Reviewer"]


class FakeProv:
    id = "claude"


@pytest.fixture
def calls(monkeypatch):
    log = []

    def fake_ask(run, label, prov, prompt, **kw):
        log.append((label, prompt))
        m = kw.get("model")
        if label == "Draft":
            return "## What it is\n- An SMS tutor that quotes live crop prices\n## Demo\n- Live text exchange"
        if m is Notes:
            return Notes(notes=[Note(anchor="SMS tutor that quotes live crop prices", note=f"{label} note one"),
                                Note(anchor="Live text exchange", note=f"{label} note two")])
        if m is Synthesis:
            return Synthesis(decisions=[Decision(topic="Scope", note_ids=[1, 2], decision="Cut the map", rationale="Product wants more, Risk wants less")],
                             open_questions=["Which crops first?"])
        if m is Plan:
            return Plan(**FULL)
        raise AssertionError((label, m))

    db.init()
    monkeypatch.setattr(pipeline, "ask", fake_ask)
    monkeypatch.setattr(pipeline, "_provider_for", lambda p: FakeProv())
    return log


def _session(c):
    return c.post("/projects", json={"description": "Help farmers sell directly to buyers", "hours": 24}, headers=AUTH).json()["id"]


def test_the_council_has_five_reviewers_and_judge_is_optional():
    db.init()
    s = db.get_settings()
    assert [k for k, v in s["personas"].items() if v] == FIVE and s["personas"]["Judge"] is False
    # reviewers saved by an older version are dropped, and the new ones appear switched on
    db.x("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", ("personas", json.dumps({"Tech Architect": True, "Judge": True})))
    s = db.get_settings()
    assert set(s["personas"]) == set(FIVE) | {"Judge"} and s["personas"]["Judge"] is True and s["personas"]["Market Reviewer"] is True
    db.x("DELETE FROM settings WHERE key='personas'")


def test_reviewers_then_synthesis_then_specification(calls):
    with TestClient(app) as c:
        pid = _session(c)
        run = Run(pid, "council", "claude")
        pipeline.run_council(run)
        labels = [l for l, _ in calls]
        assert labels[0] == "Draft" and sorted(labels[1:6]) == sorted(FIVE) and labels[6:] == ["Synthesis", "Specification"]
        syn = next(p for l, p in calls if l == "Synthesis")
        assert "[N1]" in syn and "[N10]" in syn  # every note is numbered so decisions can cite them
        spec_prompt = next(p for l, p in calls if l == "Specification")
        assert "Cut the map" in spec_prompt and "Which crops first?" in spec_prompt and "FR1" in spec_prompt
        st = c.get(f"/projects/{pid}", headers=AUTH).json()
        assert st["decisions"]["decisions"][0]["topic"] == "Scope" and st["decisions"]["open_questions"] == ["Which crops first?"]
        assert st["plan"]["requirements"]["functional"][0]["id"] == "FR1" and st["project"]["status"] == "planned"
        assert len(st["notes"]) == 10
        assert any(e["type"] == "decisions" for e in run.events)
        assert all(x["ok"] for x in st["checks"])  # the specification passes the approval checks


def test_a_failed_synthesis_does_not_stop_the_specification(calls, monkeypatch):
    inner = pipeline.ask

    def flaky(run, label, prov, prompt, **kw):
        if label == "Synthesis":
            raise RuntimeError("boom")
        return inner(run, label, prov, prompt, **kw)

    monkeypatch.setattr(pipeline, "ask", flaky)
    with TestClient(app) as c:
        pid = _session(c)
        run = Run(pid, "council", "claude")
        pipeline.run_council(run)
        assert c.get(f"/projects/{pid}", headers=AUTH).json()["plan"]["name"] == "FarmSMS"
        assert any(e["type"] == "note_error" and e["persona"] == "Synthesis" for e in run.events)


def test_a_council_with_no_notes_skips_the_synthesis(calls, monkeypatch):
    db.set_settings({"personas": {k: False for k in db.DEFAULTS["personas"]}})
    try:
        with TestClient(app) as c:
            pid = _session(c)
            pipeline.run_council(Run(pid, "council", "claude"))
            assert [l for l, _ in calls] == ["Draft", "Specification"]
    finally:
        db.set_settings({"personas": db.DEFAULTS["personas"]})


def test_deleting_a_session_removes_its_decisions(calls):
    with TestClient(app) as c:
        pid = _session(c)
        pipeline.run_council(Run(pid, "council", "claude"))
        assert db.q("SELECT 1 FROM council_decisions WHERE project_id=?", (pid,))
        c.delete(f"/projects/{pid}", headers=AUTH)
        assert not db.q("SELECT 1 FROM council_decisions WHERE project_id=?", (pid,))
