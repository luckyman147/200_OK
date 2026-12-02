"""Tests for dual timers (hackathon vs project), requirements/goals prompts, dashboard, and colleague sync."""
import os
import sys
import tempfile
import time
from pathlib import Path

_tmp = tempfile.mkdtemp(prefix="council-timers-wt-")
os.environ["COUNCIL_DATA"] = _tmp
os.environ["COUNCIL_TOKEN"] = "t0k"
os.environ["COUNCIL_NO_WARMUP"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import db, pipeline  # noqa: E402
from app.main import app  # noqa: E402

AUTH = {"Authorization": "Bearer t0k"}


@pytest.fixture(autouse=True)
def _fresh_db():
    db.init()
    yield


def test_brief_text_includes_requirements_and_goals():
    project = {
        "hours": 3,
        "params": '{"requirements": "Offline-first PWA, SQLite sync", "goals": "Working demo in 3 hours", "platform": "Web app"}',
    }
    text = pipeline._brief_text(project)
    assert "Project requirements: Offline-first PWA, SQLite sync" in text
    assert "Project goals: Working demo in 3 hours" in text
    assert "Target platform: Web app" in text


def test_hackathon_timer_and_project_timer_are_independent():
    with TestClient(app) as c:
        r = c.put(
            "/timers/hackathon",
            headers=AUTH,
            json={"title": "Global AI Hackathon", "total_hours": 48, "action": "start"},
        )
        assert r.status_code == 200
        hack = r.json()["hackathon"]
        assert hack["title"] == "Global AI Hackathon"
        assert hack["total_hours"] == 48
        assert hack["status"] == "running"

        pr = c.post(
            "/projects",
            headers=AUTH,
            json={"description": "3-hour micro service for invoice parsing.", "hours": 3},
        ).json()
        pid = pr["id"]

        t1 = c.post(
            f"/projects/{pid}/timer",
            headers=AUTH,
            json={"action": "start", "pin": True, "owner_name": "Iyed"},
        )
        assert t1.status_code == 200
        pt = t1.json()["timer"]
        assert pt["target_seconds"] == 3 * 3600
        assert pt["status"] == "running"
        assert pt["pinned"] is True
        assert pt["owner_name"] == "Iyed"

        time.sleep(0.05)
        t2 = c.post(f"/projects/{pid}/timer", headers=AUTH, json={"action": "pause"})
        assert t2.status_code == 200
        assert t2.json()["timer"]["status"] == "paused"

        dash = c.get("/dashboard", headers=AUTH).json()
        assert any(p["project_id"] == pid and p["pinned"] for p in dash["pinned"])

        # Project state includes persisted timer and PATCH /brief updates timer settings
        st = c.get(f"/projects/{pid}", headers=AUTH).json()
        assert st["timer"]["target_seconds"] == 3 * 3600
        assert st["timer"]["pinned"] is True

        upd = c.patch(
            f"/projects/{pid}/brief",
            headers=AUTH,
            json={"hours": 5, "params": {"owner_name": "Sara", "pin_timer": False}},
        )
        assert upd.status_code == 200
        assert upd.json()["timer"]["target_seconds"] == 5 * 3600
        assert upd.json()["timer"]["owner_name"] == "Sara"
        assert upd.json()["timer"]["pinned"] is False

        # Auto-stop when elapsed >= target_seconds
        c.post(f"/projects/{pid}/timer", headers=AUTH, json={"action": "start"})
        db.x("UPDATE project_timers SET target_seconds=60, started_at=? WHERE project_id=?", (time.time() - 120, pid))
        dash2 = c.get("/dashboard", headers=AUTH).json()
        item = next(p for p in dash2["projects"] if p["project_id"] == pid)
        assert item["status"] == "done"
        assert item["elapsed_seconds"] == 60.0
        row = db.one("SELECT status, started_at FROM project_timers WHERE project_id=?", (pid,))
        assert row["status"] == "done" and row["started_at"] is None
