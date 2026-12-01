"""In-memory run registry with a replayable event log, mirrored to SQLite."""
from __future__ import annotations

import json
import threading
import time
import uuid
from typing import Callable, Iterator, Optional

from . import db
from .runner import Cancelled, ProcError
from .schema import LLMJsonError


class Run:
    def __init__(self, project_id: str, stage: str, provider: str):
        self.id = uuid.uuid4().hex[:12]
        self.project_id = project_id
        self.stage = stage
        self.provider = provider
        self.status = "running"
        self.error: Optional[str] = None
        self.events: list[dict] = []
        self.cond = threading.Condition()
        self.cancel = threading.Event()
        self.tokens_in = 0  # rough counts (characters / 4), enough to compare runs
        self.tokens_out = 0
        self._tok = threading.Lock()

    def add_tokens(self, tin: int, tout: int) -> None:
        with self._tok:
            self.tokens_in += tin
            self.tokens_out += tout

    def emit(self, type_: str, **data) -> None:
        with self.cond:
            self.events.append({"i": len(self.events), "t": time.time(), "type": type_, **data})
            self.cond.notify_all()

    def finish(self, status: str, error: Optional[str] = None) -> None:
        db.x("UPDATE runs SET status=?, error=?, finished_at=?, tokens_in=?, tokens_out=? WHERE id=?",
             (status, error, db.now(), self.tokens_in, self.tokens_out, self.id))
        # Append the end event and flip the status under one lock, so a streaming
        # reader can never see "finished" without also seeing the end event.
        with self.cond:
            self.events.append({"i": len(self.events), "t": time.time(), "type": "end",
                                "status": status, "error": error})
            self.status = status
            self.error = error
            self.cond.notify_all()

    def stream(self, after: int = 0) -> Iterator[str]:
        i = after
        while True:
            with self.cond:
                while i >= len(self.events) and self.status == "running":
                    if not self.cond.wait(timeout=10):
                        break
                batch = self.events[i:]
                done = self.status != "running" and i + len(batch) >= len(self.events)
            if not batch and not done:
                yield "\n"  # heartbeat
                continue
            for ev in batch:
                yield json.dumps(ev) + "\n"
            i += len(batch)
            if done:
                return


RUNS: dict[str, Run] = {}


def active_for(project_id: str) -> Optional[Run]:
    for r in RUNS.values():
        if r.project_id == project_id and r.status == "running":
            return r
    return None


def friendly_error(e: BaseException) -> str:
    if isinstance(e, ProcError):
        lines = [ln for ln in (e.stderr or "").strip().splitlines() if ln.strip()]
        # Prefer the CLI's own error message over the stack trace below it.
        pick = next((ln for ln in lines if "error" in ln.lower()), lines[-1] if lines else "")
        return f"The CLI stopped ({e}). {pick.strip()[:300]}".strip()
    if isinstance(e, LLMJsonError):
        return f"The model's reply could not be used: {e}"
    return str(e)[:300] or e.__class__.__name__


def start(project_id: str, stage: str, provider: str, fn: Callable[[Run], None]) -> Run:
    run = Run(project_id, stage, provider)
    RUNS[run.id] = run
    ver = (db.one("SELECT challenge_version AS v FROM projects WHERE id=?", (project_id,)) or {}).get("v") or 1
    db.x("INSERT INTO runs(id,project_id,stage,provider,status,started_at,challenge_version) VALUES(?,?,?,?,?,?,?)",
         (run.id, project_id, stage, provider, "running", db.now(), ver))

    def work():
        try:
            fn(run)
            run.finish("done")
        except Cancelled:
            run.finish("stopped")
        except BaseException as e:  # noqa: BLE001
            run.finish("error", friendly_error(e))

    threading.Thread(target=work, daemon=True, name=f"run-{run.id}").start()
    return run
