import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

_tmp = tempfile.mkdtemp(prefix="council-sandbox-test-")
os.environ["COUNCIL_DATA"] = _tmp
os.environ["COUNCIL_TOKEN"] = "t0k"
os.environ["COUNCIL_NO_WARMUP"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

from app import db, sandbox  # noqa: E402
from app.runner import Cancelled  # noqa: E402

db.init()


def _node(tmp_path, scripts=None, ts=False, deps=None):
    (tmp_path / "package.json").write_text(json.dumps({"scripts": scripts or {}, "devDependencies": deps or {}}))
    if ts:
        (tmp_path / "tsconfig.json").write_text("{}")
    return tmp_path


def test_stack_detection(tmp_path):
    assert sandbox.detect_stack(tmp_path) is None
    (tmp_path / "app.py").write_text("print(1)")
    assert sandbox.detect_stack(tmp_path) == "python"
    (tmp_path / "package.json").write_text("{}")
    assert sandbox.detect_stack(tmp_path) == "node"


def test_node_phases_come_from_the_project_and_skip_what_it_lacks(tmp_path):
    w = _node(tmp_path, {"test": "vitest run", "build": "vite build"}, ts=True, deps={"typescript": "^5"})
    ph = sandbox.plan_phases(w, "node")
    assert list(ph) == ["install", "typecheck", "test", "build"]  # no lint script, so no lint phase
    assert ph["test"] == [["npm", "test"]] and ph["typecheck"] == [["npx", "--no-install", "tsc", "--noEmit"]]
    other = Path(tempfile.mkdtemp())
    assert "test" not in sandbox.plan_phases(_node(other, {"test": 'echo "Error: no test specified" && exit 1'}), "node")


def test_python_phases(tmp_path):
    (tmp_path / "requirements.txt").write_text("flask\npytest\n")
    (tmp_path / "tests").mkdir()
    ph = sandbox.plan_phases(tmp_path, "python")
    assert ph["install"][1][:3] == ["/work/.venv/bin/pip", "install", "-r"]
    assert ph["test"] == [["/work/.venv/bin/python", "-m", "pytest", "-q"]]
    assert ph["typecheck"][0][1:4] == ["-m", "compileall", "-q"]
    assert "install" not in sandbox.plan_phases(Path(tempfile.mkdtemp()), "python")


def test_the_container_command_is_locked_down(tmp_path):
    for network, expect in ((False, "none"), (True, "bridge")):
        argv = sandbox.build_argv("docker", "council-x", tmp_path, "node", ["npm", "test"], network=network)
        assert argv[:2] == ["docker", "run"] and "--rm" in argv
        assert argv[argv.index("--network") + 1] == expect
        assert argv[argv.index("--cap-drop") + 1] == "ALL" and "no-new-privileges" in argv
        assert argv[argv.index("--user") + 1] == "1000:1000"
        assert {"--cpus", "--memory", "--pids-limit", "--tmpfs"} <= set(argv)
        mounts = [argv[i + 1] for i, a in enumerate(argv) if a == "-v"]
        # the build folder and one dependency volume, nothing else
        assert mounts[0] == f"{tmp_path}:/work" and len(mounts) == 2 and mounts[1].endswith(":/work/node_modules")
        assert not any("docker.sock" in m for m in mounts)
        envs = dict(argv[i + 1].split("=", 1) for i, a in enumerate(argv) if a == "-e")
        assert set(envs) == {"HOME", "CI", "npm_config_cache", "PIP_CACHE_DIR", "PIP_DISABLE_PIP_VERSION_CHECK", "PYTHONDONTWRITEBYTECODE"}
        assert argv[-2:] == ["npm", "test"] and argv[-3] == "node:22-slim"
        assert "--privileged" not in argv and "-p" not in argv and "--publish" not in argv


def test_only_known_phases_can_run(tmp_path):
    with pytest.raises(ValueError):
        sandbox.run_phase(tmp_path, "node", "rm -rf /")
    with pytest.raises(ValueError):
        sandbox.run_phase(tmp_path, "ruby", "test")


def _scripted(monkeypatch, results):
    calls = []

    def fake_exec(argv, name, cancel, timeout, on_line=None):
        calls.append({"argv": argv, "name": name, "timeout": timeout})
        r = results.pop(0) if results else {"code": 0, "log": "", "truncated": False, "timed_out": False, "seconds": 0.1}
        for ln in r["log"].splitlines():
            if on_line:
                on_line(ln)
        return r

    monkeypatch.setattr(sandbox, "_exec", fake_exec)
    monkeypatch.setattr(sandbox, "require", lambda stack: "docker")
    return calls


def test_install_gets_network_and_owns_its_volume_everything_else_is_offline(tmp_path, monkeypatch):
    w = _node(tmp_path, {"test": "vitest run"})
    calls = _scripted(monkeypatch, [])
    sandbox.run_phase(w, "node", "install")
    chown, install = calls[0]["argv"], calls[1]["argv"]
    assert "--cap-add" in chown and "CHOWN" in chown and chown[chown.index("--network") + 1] == "none" and "chown" in chown
    assert install[install.index("--network") + 1] == "bridge" and calls[1]["timeout"] == 300
    calls.clear()
    sandbox.run_phase(w, "node", "test")
    assert len(calls) == 1 and calls[0]["argv"][calls[0]["argv"].index("--network") + 1] == "none" and calls[0]["timeout"] == 180


def test_a_failing_step_stops_the_phase_and_keeps_the_log_tail(tmp_path, monkeypatch):
    (tmp_path / "requirements.txt").write_text("nope")
    calls = _scripted(monkeypatch, [
        {"code": 0, "log": "", "truncated": False, "timed_out": False, "seconds": 0},  # chown
        {"code": 0, "log": "venv ok", "truncated": False, "timed_out": False, "seconds": 1},
        {"code": 1, "log": "x" * 20000 + "\nERROR: no matching distribution", "truncated": False, "timed_out": False, "seconds": 2}])
    r = sandbox.run_phase(tmp_path, "python", "install")
    assert not r["ok"] and r["code"] == 1 and r["seconds"] == 3
    assert len(r["tail"]) == sandbox.TAIL_CHARS and r["tail"].endswith("matching distribution")
    assert len(calls) == 3


def test_a_phase_the_project_cannot_run_is_skipped_without_docker(tmp_path):
    r = sandbox.run_phase(_node(tmp_path, {}), "node", "lint")
    assert r["skipped"] and r["ok"]


def test_cancel_propagates(tmp_path, monkeypatch):
    w = _node(tmp_path, {"test": "x"})
    monkeypatch.setattr(sandbox, "require", lambda stack: "docker")
    monkeypatch.setattr(sandbox, "_exec", lambda *a, **k: (_ for _ in ()).throw(Cancelled("stopped")))
    with pytest.raises(Cancelled):
        sandbox.run_phase(w, "node", "test")


def test_unavailable_docker_is_explained(monkeypatch):
    base = {"enabled": True, "installed": True, "running": True, "images": {"node": True, "python": True}}
    for patch, text in (({"enabled": False}, "switched off"), ({"installed": False}, "not installed"),
                        ({"running": False}, "not running"), ({"images": {"node": False}}, "Prepare sandbox")):
        monkeypatch.setattr(sandbox, "status", lambda p=patch: {**base, **p})
        with pytest.raises(sandbox.SandboxUnavailable, match=text):
            sandbox.require("node")


# ----- the real process handling, with plain Python instead of docker
def test_exec_merges_output_and_caps_it(monkeypatch):
    monkeypatch.setattr(sandbox, "OUTPUT_CAP", 1000)
    code = "import sys\nprint('out')\nsys.stderr.write('err\\n')\nfor i in range(500): print('line', i)"
    r = sandbox._exec([sys.executable, "-c", code], "n", None, 20)
    assert r["code"] == 0 and "out" in r["log"] and r["truncated"] and len(r["log"]) <= 1000


def test_exec_kills_on_timeout_and_cancel(monkeypatch):
    removed = []
    monkeypatch.setattr(sandbox, "_remove_container", removed.append)
    sleeper = [sys.executable, "-c", "import time; time.sleep(60)"]
    t0 = time.time()
    r = sandbox._exec(sleeper, "slow", None, 1)
    assert r["timed_out"] and time.time() - t0 < 15 and removed == ["slow"]
    ev = threading.Event()
    threading.Timer(0.5, ev.set).start()
    t0 = time.time()
    with pytest.raises(Cancelled):
        sandbox._exec(sleeper, "stopme", ev, 60)
    assert time.time() - t0 < 15 and "stopme" in removed


@pytest.mark.docker
def test_real_docker_runs_a_node_project(tmp_path):
    st = sandbox.status()
    if not (st["running"] and st["images"].get("node")):
        pytest.skip("Docker or the node image is not available")
    w = _node(tmp_path, {"test": "node -e \"process.exit(0)\""})
    assert sandbox.run_phase(w, "node", "install", key="t")["ok"]
    assert sandbox.run_phase(w, "node", "test", key="t")["ok"]
    sandbox.remove_volumes(w)
