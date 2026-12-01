"""Backend lifetime when the desktop app starts it ("managed" mode).

Closing the app must not stop a step that is still running. The app therefore does not kill the backend:
it tells the backend it is gone (detach), and the backend keeps working until every step has finished, then
exits by itself. If the app crashes without saying goodbye, the missing heartbeat has the same effect.
Reopening the app finds the running backend and reattaches to it.

Outside the app (tests, `uvicorn` run by hand) COUNCIL_MANAGED is not set and the backend never exits by itself.
"""
from __future__ import annotations

import json
import os
import threading
import time

from . import db

MANAGED = bool(os.environ.get("COUNCIL_MANAGED"))
GRACE = float(os.environ.get("COUNCIL_GRACE", "90"))   # seconds without a heartbeat before the app counts as gone
STATE_FILE = db.DATA_DIR / "backend.json"

state = {"last_ping": time.time(), "detached": False}


def active_runs() -> int:
    from . import runs
    return sum(1 for r in list(runs.RUNS.values()) if r.status == "running")


def ping() -> int:
    state["last_ping"] = time.time()
    state["detached"] = False
    return active_runs()


def detach() -> int:
    state["detached"] = True
    return active_runs()


def should_exit(now: float, st: dict, active: int, managed: bool = True, grace: float = GRACE) -> bool:
    """True when nobody is using the backend and nothing is running."""
    if not managed or active > 0:
        return False
    return bool(st["detached"]) or now - st["last_ping"] > grace


def forget_state() -> None:
    """Remove the saved connection details if they are ours, so the next launch does not try them."""
    try:
        saved = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if saved.get("pid") == os.getpid():
            STATE_FILE.unlink()
    except Exception:
        pass


def _quit() -> None:
    forget_state()
    os._exit(0)


exit_fn = _quit  # replaced in tests


def _watch() -> None:
    while True:
        time.sleep(2)
        if should_exit(time.time(), state, active_runs(), MANAGED):
            time.sleep(1.5)  # a last look: the app may have just reopened, or a step may have just started
            if should_exit(time.time(), state, active_runs(), MANAGED):
                exit_fn()


def start() -> None:
    state["last_ping"] = time.time()
    if MANAGED:
        threading.Thread(target=_watch, daemon=True, name="lifecycle").start()
