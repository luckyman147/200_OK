"""The build: an approved specification becomes a task graph, the tasks are built one by one, and the result is verified.

  1. A task graph is made from the frozen plan (ids, files, dependencies). It is validated and ordered here, never trusted.
  2. Each task is one build-mode call: the CLI may only Write, Edit and Read inside the build folder.
  3. install, lint, type check, test and build then run in the Docker sandbox (sandbox.py), run by this backend.
  4. A failing phase goes to a repair agent, a few times at most; whatever still fails is reported, not hidden.
  5. The README is written last, from the real results.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import threading
from collections import deque
from pathlib import Path
from typing import Iterator, Optional

from . import db, pipeline, sandbox, structure
from .runner import Cancelled
from .runs import Run
from .schema import Plan, TaskGraph

MAX_TASKS = 14
LOG_LINES_PER_PHASE = 300


# ------------------------------------------------------------------ the task graph
def _clean_path(p: str) -> str:
    p = (p or "").strip().replace("\\", "/")
    if not p or p.startswith("/") or re.match(r"^[A-Za-z]:", p) or p.startswith("~"):
        raise ValueError(f"Not a relative path: {p!r}")
    parts = [x for x in p.split("/") if x not in ("", ".")]
    if not parts or ".." in parts or parts[0] == ".git":
        raise ValueError(f"Path leaves the project folder: {p!r}")
    return "/".join(parts)


def validate_graph(tasks: list[dict]) -> list[dict]:
    """Check a task graph and return its tasks in build order. Raises ValueError saying what is wrong."""
    if not tasks:
        raise ValueError("The task graph is empty.")
    if len(tasks) > MAX_TASKS:
        raise ValueError(f"The task graph has more than {MAX_TASKS} tasks.")
    ids: list[str] = []
    for t in tasks:
        tid = str(t.get("id", "")).strip()
        if not tid or tid in ids:
            raise ValueError(f"Missing or repeated task id {tid!r}.")
        ids.append(tid)
    out: dict[str, dict] = {}
    for t in tasks:
        tid = str(t["id"]).strip()
        files = [_clean_path(f) for f in t.get("files", [])]
        if not files:
            raise ValueError(f"Task {tid} lists no files.")
        deps = [str(d).strip() for d in t.get("depends_on", [])]
        for d in deps:
            if d == tid or d not in ids:
                raise ValueError(f"Task {tid} depends on unknown or itself: {d}.")
        out[tid] = {"id": tid, "title": str(t.get("title", tid))[:120], "kind": str(t.get("kind", "feature")),
                    "files": list(dict.fromkeys(files)), "depends_on": list(dict.fromkeys(deps))}
    order: list[str] = []
    left = dict(out)
    while left:  # Kahn's algorithm; the original order breaks ties
        ready = [tid for tid in ids if tid in left and all(d in order for d in left[tid]["depends_on"])]
        if not ready:
            raise ValueError("The tasks depend on each other in a circle.")
        order.append(ready[0])
        del left[ready[0]]
    return [out[tid] for tid in order]


def _fallback_graph(plan: Plan) -> list[dict]:
    files = []
    for f in plan.file_tree:
        with contextlib.suppress(ValueError):
            files.append(_clean_path(f.path))
    return [{"id": "T1", "title": "Build the MVP", "kind": "feature", "files": files or ["README.md"], "depends_on": []}]


def _graph_rows(pid: str, version: int) -> list[dict]:
    rows = db.q("SELECT * FROM build_tasks WHERE project_id=? AND approved_version=? ORDER BY position", (pid, version))
    for r in rows:
        r["files"] = json.loads(r.get("files") or "[]")
        r["depends_on"] = json.loads(r.get("depends_on") or "[]")
    return rows


def tasks_for_state(pid: str, version: Optional[int]) -> list[dict]:
    if not version:
        return []
    return [{"id": r["task_id"], "title": r["title"], "kind": r["kind"], "files": r["files"], "depends_on": r["depends_on"],
             "status": r["status"], "attempts": r["attempts"]} for r in _graph_rows(pid, version)]


def ensure_graph(run: Run, prov, project: dict, plan: Plan, scratch: str) -> list[dict]:
    """The saved task graph for this approved version, or a new one made from the plan."""
    pid, version = run.project_id, project["approved_version"]
    rows = _graph_rows(pid, version)
    if rows:
        return rows
    run.emit("stage", stage="generate", text="Planning the build tasks")
    eco = bool(db.get_settings().get("token_saver"))
    task_range = "2 to 4 cohesive tasks" if eco else "4 to 10 small tasks"
    prompt = f"""Split the build of this approved specification into {task_range} that a coding agent builds one after
another, each in a single pass. {pipeline._brief_text(project)}

SPECIFICATION (JSON):
{json.dumps(json.loads(plan.model_dump_json()), indent=1)}

Rules: ids are T1, T2, ...; the first task is "scaffold" (project configuration, the dependency file such as package.json or
requirements.txt, the entry point); "feature" tasks implement the requirements in dependency order; one "test" task writes the
tests named in the testing strategy and makes the project's test command (npm test or pytest) run them; do NOT add a
documentation task (the README is written last, from the real results); "files" are relative paths the task creates (use the
file_tree, every file belongs to exactly one task); "depends_on" lists the ids that must be built first.

{structure.prompt_block(plan.structure)}
Reply with ONLY JSON: {{"tasks": [{{"id": "T1", "title": "...", "kind": "scaffold", "files": ["package.json"], "depends_on": []}}]}}"""
    tasks: list[dict] = []
    err = ""
    for attempt in range(2):
        try:
            res = pipeline.ask(run, "Task planner", prov, prompt + (f"\n\nYour previous graph was refused: {err}\nFix it." if err else ""),
                               cwd=scratch, tier=pipeline.tier_for("tasks"), model=TaskGraph, timeout=180, project=project)
            raw = [t.model_dump() for t in res.tasks if not (t.kind == "docs" and all(f.lower().startswith("readme") for f in t.files))]
            tasks = validate_graph(raw)
            break
        except Cancelled:
            raise
        except ValueError as e:
            err = str(e)
            run.emit("log", text=f"The task graph was refused ({err})")
    if not tasks:
        run.emit("log", text="Building everything in one task instead")
        tasks = validate_graph(_fallback_graph(plan))
    stmts = [("DELETE FROM build_tasks WHERE project_id=? AND approved_version=?", (pid, version))]
    for i, t in enumerate(tasks):
        stmts.append(("INSERT INTO build_tasks(project_id,approved_version,task_id,title,kind,files,depends_on,status,attempts,summary,position)"
                      " VALUES(?,?,?,?,?,?,?,'pending',0,'',?)",
                      (pid, version, t["id"], t["title"], t["kind"], json.dumps(t["files"]), json.dumps(t["depends_on"]), i)))
    db.xmany(stmts)
    return _graph_rows(pid, version)


# ------------------------------------------------------------------ path safety
def escapes(root: Path) -> list[str]:
    """Symlinks in the build folder that point outside it. They are removed, never followed."""
    real = os.path.realpath(root)
    bad = []
    for dirpath, dirs, files in os.walk(root, followlinks=False):
        for name in dirs + files:
            full = Path(dirpath) / name
            if full.is_symlink():
                target = os.path.realpath(full)
                if not (target == real or target.startswith(real + os.sep)):
                    bad.append(str(full.relative_to(root)).replace("\\", "/"))
    return bad


@contextlib.contextmanager
def watching(run: Run, root: Path, s: dict) -> Iterator[dict]:
    """Report files as they appear and stop the run if one resolves outside the build folder."""
    stop = threading.Event()
    seen: dict[str, int] = {}
    violation = {"hit": False}
    real = os.path.realpath(root)

    def poll():
        while not stop.is_set():
            pipeline._emit_new(run, root, real, seen, violation, s)
            stop.wait(0.5)
        pipeline._emit_new(run, root, real, seen, violation, s)

    t = threading.Thread(target=poll, daemon=True)
    t.start()
    try:
        yield violation
    finally:
        stop.set()
        t.join(timeout=3)


def _stream_build(run: Run, prov, project: dict, s: dict, root: Path, prompt: str, tier: str) -> str:
    """One build-mode call: the CLI can only Write, Edit and Read in the build folder. Returns its closing summary."""
    summary = ""
    for kind, *rest in prov.stream(prompt, cwd=str(root), mode="build", tier=tier, model=pipeline._model_for(project, prov, tier),
                                   cancel=run.cancel, timeout=float(s["build_timeout_min"]) * 60):
        if kind == "delta":
            run.emit("delta", text=rest[0])
        elif kind == "log":
            run.emit("log", text=rest[0])
        elif kind == "final":
            summary = str(rest[0])
    return summary


def _guard(run: Run, root: Path, violation: dict) -> None:
    bad = escapes(root)
    for rel in bad:
        with contextlib.suppress(OSError):
            os.unlink(root / rel)
        run.emit("violation", path=rel)
        violation["hit"] = True
    if violation["hit"]:
        raise RuntimeError("Stopped: a file resolved outside the build folder.")


# ------------------------------------------------------------------ building the tasks
def _task_prompt(project: dict, plan: Plan, task: dict, done: list[dict]) -> str:
    built = "\n".join(f"- {d['task_id']} {d['title']}: {', '.join(d['files'])}" + (f". {d['summary']}" if d.get("summary") else "")
                      for d in done) or "(nothing yet)"
    return f"""You are building ONE task of a small, working MVP in the current directory for a hackathon team.\n{pipeline._brief_text(project)}

THE APPROVED SPECIFICATION (JSON):
{json.dumps(json.loads(plan.model_dump_json()), indent=1)}

ALREADY BUILT:\n{built}

THIS TASK: {task['id']} - {task['title']} ({task['kind']})
Files to create: {', '.join(task['files'])}

Rules:
- Create the files with the Write tool, using relative paths inside the current directory only. Edit earlier files only to connect them (imports, routes, dependencies).
- You have no shell. Keep the code short and working, and follow the specification, its ids and its acceptance criteria.
- List every dependency in package.json or requirements.txt; the project is installed and tested later in a sandbox with `npm install` and `npm test` (Node) or `pip install -r requirements.txt` and `pytest` (Python).
- Write any text a user of the app will read in {pipeline.lang_name()}. Keep code, identifiers and file names in English.
- AGENTS.md in this folder holds the project's rules. Follow them.
{structure.prompt_block(plan.structure)}
- When the files are written, reply with one or two sentences saying what exists now (names and what they do), nothing else."""


def run_tasks(run: Run, prov, project: dict, s: dict, root: Path, plan: Plan, graph: list[dict]) -> None:
    pid, version = run.project_id, project["approved_version"]
    total = len(graph)
    run.emit("tasks", tasks=tasks_for_state(pid, version))
    with watching(run, root, s) as violation:
        for i, t in enumerate(graph):
            tid = t["task_id"]
            rows = {r["task_id"]: r for r in _graph_rows(pid, version)}
            row = rows[tid]
            if row["status"] == "done":
                continue
            done = [r for r in rows.values() if r["status"] == "done"]
            db.x("UPDATE build_tasks SET status='running', attempts=attempts+1 WHERE project_id=? AND approved_version=? AND task_id=?", (pid, version, tid))
            run.emit("task", id=tid, title=row["title"], status="running", index=i + 1, total=total)
            task = {"id": tid, "title": row["title"], "kind": row["kind"], "files": row["files"]}
            try:
                summary = _stream_build(run, prov, project, s, root, _task_prompt(project, plan, task, done), "strong")
            except BaseException:
                db.x("UPDATE build_tasks SET status='failed' WHERE project_id=? AND approved_version=? AND task_id=?", (pid, version, tid))
                run.emit("task", id=tid, title=row["title"], status="failed", index=i + 1, total=total)
                raise
            _guard(run, root, violation)
            if violation["hit"]:
                raise RuntimeError("Stopped: a file resolved outside the build folder.")
            db.x("UPDATE build_tasks SET status='done', summary=? WHERE project_id=? AND approved_version=? AND task_id=?",
                 (summary[:300], pid, version, tid))
            run.emit("task", id=tid, title=row["title"], status="done", index=i + 1, total=total, summary=summary[:300])
            run.emit("summary", text=summary)


# ------------------------------------------------------------------ verification and repair
def _repair_prompt(project: dict, plan: Plan, phase: str, result: dict) -> str:
    full = json.loads(plan.model_dump_json())
    spec_json = json.dumps({k: full[k] for k in ("name", "stack", "architecture", "testing", "file_tree")}, indent=1)
    return f"""A command failed in this project's sandbox. Fix the project files so it passes.
{pipeline._brief_text(project)}

PHASE THAT FAILED: {phase} (exit code {result['code']}{', timed out' if result.get('timed_out') else ''})
LOG (the end of it):
{result['tail']}

PART OF THE SPECIFICATION:
{spec_json}

Rules: use the Write, Edit and Read tools inside the current directory only; you have no shell. Change as little as you
need. Never delete or weaken a test to make it pass; fix the code instead. If a dependency is missing, add it to
package.json or requirements.txt. Reply with one short sentence saying what you changed."""


def verify(run: Run, prov, project: dict, s: dict, root: Path, plan: Plan, *, repair: bool) -> dict:
    """Run every phase in the sandbox, repairing failures a few times. Returns (and stores) the verification report."""
    pid, version = run.project_id, project["approved_version"]
    report: dict = {"available": False, "reason": "", "stack": None, "phases": [], "repairs": 0}
    stack = sandbox.detect_stack(root)
    report["stack"] = stack
    if not stack:
        report["reason"] = "No Node or Python project was found, so there was nothing to run."
    else:
        try:
            sandbox.require(stack)
            report["available"] = True
        except sandbox.SandboxUnavailable as e:
            report["reason"] = str(e)
    if not report["available"]:
        run.emit("verify", status="skipped", reason=report["reason"])
        _save_report(pid, version, report)
        return report

    raw_attempts = int(s.get("build_repair_attempts", 3))
    max_attempts = (min(raw_attempts, 1) if s.get("token_saver") else raw_attempts) if repair else 0
    key = run.id

    def run_one(phase: str) -> dict:
        count = 0

        def on_line(line: str) -> None:
            nonlocal count
            count += 1
            if count <= LOG_LINES_PER_PHASE:
                run.emit("phase_log", phase=phase, text=line[:300])

        run.emit("phase", phase=phase, status="running")
        return sandbox.run_phase(root, stack, phase, cancel=run.cancel, key=key, on_line=on_line)

    def record(phase: str, r: dict, attempts: int) -> dict:
        status = "skipped" if r["skipped"] else "passed" if r["ok"] else ("needs_attention" if attempts >= max_attempts else "failed")
        entry = {"phase": phase, "status": status, "attempts": attempts, "seconds": r["seconds"], "code": r["code"],
                 "tail": r["tail"], "truncated": r["truncated"], "timed_out": r["timed_out"]}
        run.emit("phase", phase=phase, status=status, attempts=attempts, seconds=r["seconds"])
        return entry

    for phase in sandbox.PHASES:
        if phase not in sandbox.plan_phases(root, stack):
            continue
        attempts = 0
        while True:
            r = run_one(phase)
            if r["ok"] or attempts >= max_attempts:
                break
            attempts += 1
            report["repairs"] += 1
            run.emit("phase", phase=phase, status="repairing", attempts=attempts)
            with watching(run, root, s) as violation:
                fix = _stream_build(run, prov, project, s, root, _repair_prompt(project, plan, phase, r), pipeline.tier_for("repair"))
                _guard(run, root, violation)
            run.emit("summary", text=fix)
        entry = record(phase, r, attempts)
        report["phases"].append(entry)
        if phase == "install" and entry["status"] in ("failed", "needs_attention"):
            break  # nothing after a failed install can mean anything
    # After repairs, run everything once more so the report describes the files as they now are.
    if report["repairs"]:
        final = []
        for phase in sandbox.PHASES:
            if phase in sandbox.plan_phases(root, stack):
                final.append(record(phase, run_one(phase), max_attempts))
                if phase == "install" and final[-1]["status"] != "passed":
                    break
        for e in final:
            prev = next((p for p in report["phases"] if p["phase"] == e["phase"]), None)
            e["attempts"] = prev["attempts"] if prev else 0
        report["phases"] = final
    _save_report(pid, version, report)
    run.emit("verify", status="done", report=report)
    return report


def _save_report(pid: str, version: int, report: dict) -> None:
    db.x("INSERT OR REPLACE INTO build_reports(project_id,approved_version,data,created_at) VALUES(?,?,?,?)",
         (pid, version, json.dumps(report), db.now()))


def report_for_state(pid: str, version: Optional[int]) -> Optional[dict]:
    if not version:
        return None
    row = db.one("SELECT data FROM build_reports WHERE project_id=? AND approved_version=?", (pid, version))
    try:
        return json.loads(row["data"]) if row else None
    except ValueError:
        return None


def write_readme(run: Run, prov, project: dict, s: dict, root: Path, plan: Plan, report: dict) -> None:
    lines = []
    for p in report.get("phases", []):
        lines.append(f"- {p['phase']}: {p['status']}" + (f" after {p['attempts']} repair attempt(s)" if p["attempts"] else ""))
    result = "\n".join(lines) if lines else f"(not run: {report.get('reason') or 'no sandbox'})"
    prompt = f"""Write README.md in the current directory for this project. Use the Write tool.
{pipeline._brief_text(project)}
PROJECT: {plan.name}. {plan.pitch}
STACK: {json.dumps(plan.stack.model_dump())}
FILES: {', '.join(sorted(pipeline._list_files(root))[:60])}
SANDBOX RESULTS (real, do not invent others):\n{result}

Include: what it does, the exact commands to install and run it and to run the tests (npm install / npm start / npm test, or
python -m venv, pip install -r requirements.txt, the run command, pytest), and an honest "Status" section saying which checks
passed and which did not. Write it in {pipeline.lang_name()}; keep code, commands and file names in English.
Reply with one sentence."""
    with watching(run, root, s) as violation:
        _stream_build(run, prov, project, s, root, prompt, "fast")
        _guard(run, root, violation)


# ------------------------------------------------------------------ entry points
def _approved_plan(project: dict) -> Plan:
    row = db.one("SELECT plan_json FROM plan_versions WHERE project_id=? AND version=?", (project["id"], project["approved_version"]))
    plan = Plan.model_validate_json(row["plan_json"])
    if not plan.structure.preset:  # a plan made before structure rules existed gets the preset chosen in Settings
        plan.structure = structure.for_plan(plan, db.get_settings().get("structure_preset"))
    return plan


def run_build(run: Run) -> None:
    project = pipeline.project_row(run.project_id)
    s = db.get_settings()
    if project["status"] not in ("approved", "building", "built") or not project["build_dir"]:
        raise ValueError("Approve the plan before building.")
    prov = pipeline._provider_for(project)
    root = Path(project["build_dir"])
    root.mkdir(parents=True, exist_ok=True)
    if any(root.iterdir()) and project["status"] != "building":
        raise ValueError("The build folder is not empty. 200 OK only builds in empty folders.")
    plan = _approved_plan(project)
    db.x("UPDATE projects SET status='building' WHERE id=?", (run.project_id,))
    run.emit("stage", stage="generate", text="Starting the build", build_dir=str(root))
    scratch = pipeline._scratch()
    written = structure.write_project_files(root, plan, plan.structure)  # AGENTS.md and the config files come first
    if written:
        run.emit("log", text="Added AGENTS.md and the project config files")

    graph = ensure_graph(run, prov, project, plan, scratch)
    for r in graph:  # a stopped or failed run is resumed: unfinished tasks start again
        if r["status"] != "done":
            db.x("UPDATE build_tasks SET status='pending' WHERE project_id=? AND approved_version=? AND task_id=?",
                 (run.project_id, project["approved_version"], r["task_id"]))
    graph = _graph_rows(run.project_id, project["approved_version"])
    run_tasks(run, prov, project, s, root, plan, graph)
    if run.cancel.is_set():
        raise Cancelled("stopped")

    run.emit("stage", stage="generate", text="Testing the project in the sandbox")
    report = verify(run, prov, project, s, root, plan, repair=True)
    if run.cancel.is_set():
        raise Cancelled("stopped")
    run.emit("stage", stage="generate", text="Writing the README")
    write_readme(run, prov, project, s, root, plan, report)
    files = pipeline._list_files(root)
    db.x("UPDATE projects SET status='built', updated_at=? WHERE id=?", (db.now(), run.project_id))
    run.emit("built", count=len(files), build_dir=str(root))


def run_verify(run: Run, repair: bool = False) -> None:
    """Run the sandbox checks again on a built project; with repair=True failures are also sent to the repair agent."""
    project = pipeline.project_row(run.project_id)
    s = db.get_settings()
    if project["status"] not in ("approved", "built") or not project["build_dir"]:
        raise ValueError("Build the project first.")
    root = Path(project["build_dir"])
    if not root.exists() or not any(root.iterdir()):
        raise ValueError("Build the project first.")
    run.emit("stage", stage="verify", text="Testing the project in the sandbox")
    verify(run, pipeline._provider_for(project), project, s, root, _approved_plan(project), repair=repair)
