import json
import os
import re
import sys
import tempfile
from pathlib import Path

_tmp = tempfile.mkdtemp(prefix="council-build-test-")
os.environ["COUNCIL_DATA"] = _tmp
os.environ["COUNCIL_TOKEN"] = "t0k"
os.environ["COUNCIL_NO_WARMUP"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import build, db, pipeline, sandbox  # noqa: E402
from app.main import app  # noqa: E402
from app.runs import Run  # noqa: E402
from app.schema import BuildTask, Plan, TaskGraph  # noqa: E402
from tests.test_spec import FULL  # noqa: E402

AUTH = {"Authorization": "Bearer t0k"}


def T(id, files, deps=(), kind="feature"):
    return {"id": id, "title": f"Task {id}", "kind": kind, "files": list(files), "depends_on": list(deps)}


# ------------------------------------------------------------------ the graph
def test_a_valid_graph_is_put_in_dependency_order():
    out = build.validate_graph([T("T3", ["c.js"], ["T2"]), T("T1", ["package.json"], kind="scaffold"), T("T2", ["b.js"], ["T1"])])
    assert [t["id"] for t in out] == ["T1", "T2", "T3"]
    assert out[0]["files"] == ["package.json"]


@pytest.mark.parametrize("tasks,text", [
    ([], "empty"),
    ([T("T1", ["a"], ["T2"]), T("T2", ["b"], ["T1"])], "circle"),
    ([T("T1", ["a"], ["T9"])], "unknown"),
    ([T("T1", ["a"], ["T1"])], "itself"),
    ([T("T1", ["a"]), T("T1", ["b"])], "repeated"),
    ([T("T1", [])], "no files"),
    ([T("T1", ["/etc/passwd"])], "relative"),
    ([T("T1", ["C:\\x\\y.js"])], "relative"),
    ([T("T1", ["../outside.js"])], "leaves"),
    ([T("T1", ["a/../../b"])], "leaves"),
    ([T("T1", [".git/config"])], "leaves"),
    ([T(f"T{i}", [f"f{i}"]) for i in range(15)], "more than"),
])
def test_bad_graphs_are_refused(tasks, text):
    with pytest.raises(ValueError, match=text):
        build.validate_graph(tasks)


def test_paths_are_normalised():
    out = build.validate_graph([T("T1", ["./src//a.js", "src\\a.js", "src/b.js"])])
    assert out[0]["files"] == ["src/a.js", "src/b.js"]


def test_symlinks_that_leave_the_folder_are_found(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "ok.txt").write_text("x")
    outside = tmp_path / "secret.txt"
    outside.write_text("s")
    try:
        os.symlink(outside, root / "link.txt")
        os.symlink(root / "ok.txt", root / "inside.txt")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not allowed here")
    assert build.escapes(root) == ["link.txt"]


# ------------------------------------------------------------------ a whole build with fakes
class FakeProv:
    id = "claude"

    def __init__(self, calls, fail_on=None):
        self.calls, self.fail_on = calls, fail_on

    def stream(self, prompt, *, cwd, mode, tier, cancel=None, timeout=None, model=None):
        assert mode == "build" and Path(cwd).exists()
        self.calls.append(prompt)
        m = re.search(r"Files to create: (.*)", prompt)
        if m:
            tid = re.search(r"THIS TASK: (\S+)", prompt).group(1)
            if self.fail_on == tid:
                raise RuntimeError("CLI died")
            for f in m.group(1).split(", "):
                p = Path(cwd) / f
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("// " + f)
            yield ("final", f"Built {tid}.")
        elif "A command failed" in prompt:
            (Path(cwd) / "fixed.txt").write_text("fixed")
            yield ("final", "Fixed the test.")
        else:
            (Path(cwd) / "README.md").write_text("# readme")
            yield ("final", "Wrote the README.")


@pytest.fixture
def env(monkeypatch):
    db.init()
    calls = []
    prov = FakeProv(calls)
    graph = [T("T1", ["package.json"], kind="scaffold"), T("T2", ["src/app.js"], ["T1"]), T("T3", ["test/app.test.js"], ["T2"], "test")]
    monkeypatch.setattr(pipeline, "_provider_for", lambda p: prov)
    monkeypatch.setattr(pipeline, "ask", lambda *a, **k: TaskGraph(tasks=[BuildTask(**t) for t in graph]))
    monkeypatch.setattr(sandbox, "require", lambda stack: (_ for _ in ()).throw(sandbox.SandboxUnavailable("Docker is not running.")))
    with TestClient(app) as c:
        pid = c.post("/projects", json={"description": "Help farmers sell directly to buyers", "hours": 24}, headers=AUTH).json()["id"]
        pipeline.add_plan_version(pid, Plan(**FULL), "council")
        c.post(f"/projects/{pid}/approve", json={"force": True}, headers=AUTH)
        yield c, pid, calls, prov, monkeypatch


def _build(pid):
    run = Run(pid, "generate", "claude")
    build.run_build(run)
    return run


def _tasks(c, pid):
    return {t["id"]: t["status"] for t in c.get(f"/projects/{pid}", headers=AUTH).json()["build"]["tasks"]}


def test_tasks_are_built_in_order_and_the_readme_comes_last(env):
    c, pid, calls, prov, mp = env
    run = _build(pid)
    st = c.get(f"/projects/{pid}", headers=AUTH).json()
    assert st["project"]["status"] == "built" and _tasks(c, pid) == {"T1": "done", "T2": "done", "T3": "done"}
    tasks = [x for x in calls if "THIS TASK" in x]
    assert [re.search(r"THIS TASK: (\S+)", x).group(1) for x in tasks] == ["T1", "T2", "T3"]
    assert "Built T1." in tasks[1] and "package.json" in tasks[1]  # later tasks see what was built before
    assert "Write README.md" in calls[-1] and "(not run: Docker is not running.)" in calls[-1]
    root = Path(st["project"]["build_dir"])
    assert (root / "src" / "app.js").exists() and (root / "README.md").exists()
    # without Docker the build still finishes and says why nothing was tested
    assert st["build"]["report"]["available"] is False and "Docker is not running" in st["build"]["report"]["reason"]
    ev = [e for e in run.events if e["type"] == "task"]
    assert [(e["id"], e["status"]) for e in ev] == [("T1", "running"), ("T1", "done"), ("T2", "running"), ("T2", "done"), ("T3", "running"), ("T3", "done")]


def test_a_failed_task_is_resumed_without_redoing_the_finished_ones(env):
    c, pid, calls, prov, mp = env
    prov.fail_on = "T2"
    with pytest.raises(RuntimeError):
        _build(pid)
    assert _tasks(c, pid) == {"T1": "done", "T2": "failed", "T3": "pending"}
    assert c.get(f"/projects/{pid}", headers=AUTH).json()["project"]["status"] == "building"
    prov.fail_on = None
    calls.clear()
    _build(pid)
    assert [re.search(r"THIS TASK: (\S+)", x).group(1) for x in calls if "THIS TASK" in x] == ["T2", "T3"]
    assert set(_tasks(c, pid).values()) == {"done"}


def test_a_broken_graph_falls_back_to_one_task(env):
    c, pid, calls, prov, mp = env
    mp.setattr(pipeline, "ask", lambda *a, **k: TaskGraph(tasks=[BuildTask(**T("T1", ["a"], ["T2"])), BuildTask(**T("T2", ["b"], ["T1"]))]))
    run = _build(pid)
    assert list(_tasks(c, pid)) == ["T1"] and sum("THIS TASK" in x for x in calls) == 1
    assert any(e["type"] == "log" and "one task" in e["text"] for e in run.events)


def test_a_docs_only_task_is_dropped(env):
    c, pid, calls, prov, mp = env
    mp.setattr(pipeline, "ask", lambda *a, **k: TaskGraph(tasks=[BuildTask(**T("T1", ["a.js"])), BuildTask(**T("T2", ["README.md"], ["T1"], "docs"))]))
    _build(pid)
    assert list(_tasks(c, pid)) == ["T1"]


def test_paths_outside_the_folder_from_a_model_graph_are_refused(env):
    c, pid, calls, prov, mp = env
    mp.setattr(pipeline, "ask", lambda *a, **k: TaskGraph(tasks=[BuildTask(**T("T1", ["../../evil.sh"]))]))
    _build(pid)
    root = Path(c.get(f"/projects/{pid}", headers=AUTH).json()["project"]["build_dir"])
    assert not (root.parent.parent / "evil.sh").exists()
    assert list(_tasks(c, pid)) == ["T1"] and all(".." not in x for x in build._fallback_graph(Plan(**FULL))[0]["files"])


# ------------------------------------------------------------------ verification and repair
def _sandbox(mp, outcomes, phases=("install", "test")):
    """outcomes: phase -> list of ok flags, used in order (the last one repeats)."""
    runs = {p: 0 for p in phases}
    log = []
    mp.setattr(sandbox, "require", lambda stack: "docker")
    mp.setattr(sandbox, "detect_stack", lambda root: "node")
    mp.setattr(sandbox, "plan_phases", lambda root, stack: {p: [["x"]] for p in phases})

    def fake(root, stack, phase, *, cancel=None, key="run", on_line=None):
        seq = outcomes.get(phase, [True])
        ok = seq[min(runs[phase], len(seq) - 1)]
        runs[phase] += 1
        log.append((phase, ok))
        if on_line:
            on_line(f"{phase} output")
        return {"phase": phase, "ok": ok, "skipped": False, "code": 0 if ok else 1, "seconds": 0.5,
                "log": "" if ok else "FAIL: 1 test failed", "tail": "" if ok else "FAIL: 1 test failed", "truncated": False, "timed_out": False}

    mp.setattr(sandbox, "run_phase", fake)
    return log


def test_a_failing_test_is_repaired_and_the_phases_are_confirmed_again(env):
    c, pid, calls, prov, mp = env
    log = _sandbox(mp, {"test": [False, True]})
    run = _build(pid)
    rep = c.get(f"/projects/{pid}", headers=AUTH).json()["build"]["report"]
    assert rep["available"] and rep["repairs"] == 1
    assert {p["phase"]: (p["status"], p["attempts"]) for p in rep["phases"]} == {"install": ("passed", 0), "test": ("passed", 1)}
    assert sum("A command failed" in x for x in calls) == 1
    repair = next(x for x in calls if "A command failed" in x)
    assert "FAIL: 1 test failed" in repair and "PHASE THAT FAILED: test" in repair and "Never delete or weaken a test" in repair
    assert log == [("install", True), ("test", False), ("test", True), ("install", True), ("test", True)]  # then everything once more
    assert "install: passed" in calls[-1] and "test: passed after 1 repair attempt" in calls[-1]
    assert any(e["type"] == "phase" and e["status"] == "repairing" for e in run.events)


def test_repairs_stop_after_the_set_number_of_attempts(env):
    c, pid, calls, prov, mp = env
    db.set_settings({"build_repair_attempts": 2})
    try:
        _sandbox(mp, {"test": [False]})
        _build(pid)
        rep = c.get(f"/projects/{pid}", headers=AUTH).json()["build"]["report"]
        test = next(p for p in rep["phases"] if p["phase"] == "test")
        assert test["status"] == "needs_attention" and test["attempts"] == 2 and "FAIL" in test["tail"]
        assert sum("A command failed" in x for x in calls) == 2
        assert c.get(f"/projects/{pid}", headers=AUTH).json()["project"]["status"] == "built"  # reported, not hidden, not looped
        assert "needs_attention" in calls[-1]
    finally:
        db.set_settings({"build_repair_attempts": 3})


def test_nothing_runs_after_a_failed_install(env):
    c, pid, calls, prov, mp = env
    log = _sandbox(mp, {"install": [False]})
    _build(pid)
    assert {p for p, _ in log} == {"install"}


def test_rerunning_the_tests_does_not_repair_unless_asked(env):
    c, pid, calls, prov, mp = env
    _build(pid)
    _sandbox(mp, {"test": [False]})
    calls.clear()
    build.run_verify(Run(pid, "verify", "claude"), repair=False)
    assert calls == []  # no model call
    assert next(p for p in c.get(f"/projects/{pid}", headers=AUTH).json()["build"]["report"]["phases"] if p["phase"] == "test")["status"] != "passed"
    build.run_verify(Run(pid, "verify", "claude"), repair=True)
    assert any("A command failed" in x for x in calls)
    fresh = c.post("/projects", json={"description": "Help farmers sell directly to buyers"}, headers=AUTH).json()["id"]
    with pytest.raises(ValueError, match="Build the project first"):
        build.run_verify(Run(fresh, "verify", "claude"))


def test_build_and_verify_routes_need_a_built_project(env):
    c, pid, calls, prov, mp = env
    other = c.post("/projects", json={"description": "Help farmers sell directly to buyers"}, headers=AUTH).json()["id"]
    assert c.post(f"/projects/{other}/build/verify", headers=AUTH).status_code in (200, 400)  # the run itself reports the error
    assert c.post(f"/projects/nope/build/verify", headers=AUTH).status_code == 404


def test_deleting_a_session_removes_tasks_and_reports(env):
    c, pid, calls, prov, mp = env
    _build(pid)
    assert db.q("SELECT 1 FROM build_tasks WHERE project_id=?", (pid,)) and db.q("SELECT 1 FROM build_reports WHERE project_id=?", (pid,))
    c.delete(f"/projects/{pid}", headers=AUTH)
    assert not db.q("SELECT 1 FROM build_tasks WHERE project_id=?", (pid,)) and not db.q("SELECT 1 FROM build_reports WHERE project_id=?", (pid,))
