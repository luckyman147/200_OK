"""Closing the app must not stop a running step: the backend outlives the window and exits when it is idle."""
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

os.environ["COUNCIL_DATA"] = tempfile.mkdtemp(prefix="200ok-life-test-")
os.environ["COUNCIL_TOKEN"] = "t0k"
os.environ["COUNCIL_NO_WARMUP"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import lifecycle, runs  # noqa: E402
from app.main import app  # noqa: E402

AUTH = {"Authorization": "Bearer t0k"}
NOW = 1000.0


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setattr(runs, "RUNS", {})
    lifecycle.state.update(last_ping=time.time(), detached=False)


def running_run():
    r = runs.Run("p", "research", "claude")
    runs.RUNS[r.id] = r
    return r


@pytest.mark.parametrize("detached,age,active,managed,expected", [
    (True, 0, 0, True, True),        # the app said goodbye and nothing is running: exit
    (True, 0, 1, True, False),       # the app is gone but a step is running: keep going
    (False, 10, 0, True, False),     # heartbeat is recent: the app is still there
    (False, 200, 0, True, True),     # heartbeat stopped (the app crashed) and nothing is running: exit
    (False, 200, 2, True, False),    # heartbeat stopped but steps are running: finish them first
    (True, 0, 0, False, False),      # not started by the app (tests, run by hand): never exit by itself
])
def test_when_the_backend_exits(detached, age, active, managed, expected):
    st = {"last_ping": NOW - age, "detached": detached}
    assert lifecycle.should_exit(NOW, st, active, managed, grace=90) is expected


def test_active_runs_counts_only_running_steps():
    a = running_run()
    b = running_run()
    b.status = "done"
    assert lifecycle.active_runs() == 1
    a.status = "error"
    assert lifecycle.active_runs() == 0


def test_detach_keeps_running_steps_alive_and_a_heartbeat_cancels_the_detach():
    run = running_run()
    with TestClient(app) as c:
        assert c.post("/lifecycle/detach").status_code == 401           # needs the token like everything else
        r = c.post("/lifecycle/detach", headers=AUTH).json()
        assert r == {"active_runs": 1, "keeps_running": True} and lifecycle.state["detached"] is True
        assert lifecycle.should_exit(time.time(), lifecycle.state, lifecycle.active_runs(), True) is False
        run.status = "done"
        assert lifecycle.should_exit(time.time(), lifecycle.state, lifecycle.active_runs(), True) is True   # now idle: it goes
        # the app reopened in time: its heartbeat undoes the detach
        assert c.post("/lifecycle/ping", headers=AUTH).json() == {"active_runs": 0}
        assert lifecycle.state["detached"] is False
        assert lifecycle.should_exit(time.time(), lifecycle.state, 0, True) is False


def test_health_reports_active_runs_without_a_token():
    running_run()
    with TestClient(app) as c:
        assert c.get("/health").json()["active_runs"] == 1


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_the_watchdog_exits_only_after_the_last_step_finishes(monkeypatch):
    done = threading.Event()
    monkeypatch.setattr(lifecycle, "MANAGED", True)
    real_sleep = time.sleep
    monkeypatch.setattr(lifecycle.time, "sleep", lambda s: real_sleep(0.02))  # run the loop fast

    def fake_exit():
        done.set()
        raise SystemExit  # ends the watchdog thread

    monkeypatch.setattr(lifecycle, "exit_fn", fake_exit)
    run = running_run()
    lifecycle.state["detached"] = True
    threading.Thread(target=lifecycle._watch, daemon=True).start()
    assert not done.wait(0.5)            # a step is running, so it keeps going
    run.status = "done"
    assert done.wait(3)                  # the step finished, so it exits


def test_the_saved_connection_file_is_removed_only_by_its_own_backend(monkeypatch):
    f = Path(tempfile.mkdtemp()) / "backend.json"
    monkeypatch.setattr(lifecycle, "STATE_FILE", f)
    f.write_text(json.dumps({"pid": os.getpid() + 12345, "port": 1, "token": "x"}))
    lifecycle.forget_state()
    assert f.exists()                    # someone else's entry stays
    f.write_text(json.dumps({"pid": os.getpid(), "port": 1, "token": "x"}))
    lifecycle.forget_state()
    assert not f.exists()
