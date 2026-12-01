"""Real test of "closing the app must not stop a running step", with the real Electron app and backend.

A mock OpenAI-compatible server answers slowly, so a research step takes about 20 seconds. Scenarios:
  A. close the app mid-step: the step finishes in the background, then the backend exits by itself
  B. close mid-step and reopen: the new window reuses the same backend and sees the step still running
  C. close with nothing running: the backend exits straight away
  D. the app crashes (no goodbye): the missing heartbeat makes an idle backend exit
Run: python tests/bg_check.py        (uses a temporary data folder, never your real one)
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import test_apiproviders as mock  # noqa: E402  (provides the slow mock model server)

APP = HERE.parents[1] / "desktop"
ELECTRON = APP / "node_modules" / "electron" / "dist" / "electron.exe"
DATA = Path(tempfile.mkdtemp(prefix="council-bg-"))
GRACE = 20
srv = ThreadingHTTPServer(("127.0.0.1", 0), mock.Mock)
threading.Thread(target=srv.serve_forever, daemon=True).start()
MOCK = f"http://127.0.0.1:{srv.server_address[1]}/v1"
state_file = DATA / "backend.json"


def ps(cmd: str) -> str:
    return subprocess.run(["powershell", "-NoProfile", "-Command", cmd], capture_output=True, text=True).stdout.strip()


def alive(pid: int) -> bool:
    out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
    return str(pid) in out


def app_processes() -> int:
    """How many processes of the app THIS test launched (its debug port marks them); your own window is never counted."""
    return int(ps("(Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'electron.exe' -and $_.CommandLine -match 'remote-debugging-port=9444' } | Measure-Object).Count") or 0)


def cleanup():
    """Stop only what this test started: windows with its debug port, and the backend named in its own state file."""
    ps("Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'electron.exe' -and $_.CommandLine -match 'remote-debugging-port=9444' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }")
    try:
        pid = json.loads(state_file.read_text())["pid"]
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
    except Exception:
        pass


def launch():
    env = {k: v for k, v in os.environ.items() if k not in ("COUNCIL_API", "COUNCIL_TOKEN")}
    env.update(COUNCIL_DATA=str(DATA), COUNCIL_GRACE=str(GRACE))
    return subprocess.Popen([str(ELECTRON), str(APP), "--remote-debugging-port=9444", f"--user-data-dir={DATA / 'electron-profile'}"], env=env)


def wait_for(cond, timeout, what):
    t0 = time.time()
    while time.time() - t0 < timeout:
        v = cond()
        if v:
            return v
        time.sleep(0.5)
    raise AssertionError(f"timed out waiting for: {what}")


def backend():
    """The running backend's connection details, once it answers."""
    def ok():
        try:
            st = json.loads(state_file.read_text())
            r = httpx.get(f"http://127.0.0.1:{st['port']}/health", timeout=2)
            return st if r.status_code == 200 else None
        except Exception:
            return None
    try:
        return wait_for(ok, 60, "the backend to answer")
    except AssertionError:
        print("DEBUG data dir:", sorted(x.name for x in DATA.iterdir()))
        print("DEBUG backend.json:", state_file.read_text() if state_file.exists() else "(missing)")
        log = DATA / "backend.log"
        print("DEBUG log tail:", log.read_text(errors="replace")[-600:] if log.exists() else "(no log)")
        raise


def api(st):
    return httpx.Client(base_url=f"http://127.0.0.1:{st['port']}", headers={"Authorization": f"Bearer {st['token']}"}, timeout=30)


def close_window():
    """Close the window of the app this test launched, like clicking its X. Only that one."""
    ps("Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'electron.exe' -and $_.CommandLine -match 'remote-debugging-port=9444' -and $_.CommandLine -notmatch '--type=' } | ForEach-Object { (Get-Process -Id $_.ProcessId -ErrorAction SilentlyContinue).CloseMainWindow() | Out-Null }")


def kill_app():
    ps("Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'electron.exe' -and $_.CommandLine -match 'remote-debugging-port=9444' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }")


def start_slow_step(c):
    c.post("/api-providers", json={"label": "Slow Lab", "base_url": MOCK, "needs_key": False})
    pid = c.post("/projects", json={"description": "Help restaurants sell leftover meals to nearby students",
                                    "provider": "custom-slow-lab"}).json()["id"]
    c.patch(f"/projects/{pid}/session", json={"model_fast": "slow-model", "model_strong": "slow-model"})
    run = c.post(f"/projects/{pid}/research").json()["run_id"]
    wait_for(lambda: c.get("/health").json()["active_runs"] == 1, 15, "the step to be running")
    return pid, run


def run_status(c, pid):
    return c.get(f"/projects/{pid}").json()["runs"][0]


def banner(s):
    print(f"\n=== {s}")


try:
    # ------------------------------------------------------------------ A: close mid-step
    banner("A. close the app while a step is running")
    app = launch()
    st = backend()
    c = api(st)
    print("backend pid", st["pid"], "| app processes:", app_processes())
    pid_a, run_a = start_slow_step(c)
    t_close = time.time()
    close_window()
    wait_for(lambda: app_processes() == 0, 15, "the app to close")
    print(f"app closed after {time.time() - t_close:.1f}s")
    assert alive(st["pid"]), "the backend was stopped with the app"
    h = httpx.get(f"http://127.0.0.1:{st['port']}/health", timeout=3).json()
    print("backend still answering, active steps:", h["active_runs"])
    assert h["active_runs"] == 1, "the step stopped when the app closed"
    final = wait_for(lambda: (r := run_status(c, pid_a))["status"] != "running" and r, 90, "the step to finish")
    print("step finished in the background:", final["status"], "|", (final["error"] or "")[:70])
    assert final["status"] in ("done", "error") and final["finished_at"], final   # it ran to its natural end (this mock reply is not JSON)
    assert "stopped" not in (final["error"] or "").lower()
    wait_for(lambda: not alive(st["pid"]), 20, "the idle backend to exit by itself")
    assert not state_file.exists(), "the connection file was left behind"
    print("backend exited by itself after the step ended; connection file removed")

    # ------------------------------------------------------------------ B: close mid-step, reopen
    banner("B. close mid-step, then reopen the app")
    app = launch()
    st = backend()
    c = api(st)
    pid_b, run_b = start_slow_step(c)
    close_window()
    wait_for(lambda: app_processes() == 0, 15, "the app to close")
    assert alive(st["pid"])
    app = launch()
    wait_for(lambda: app_processes() > 0, 20, "the app to reopen")
    time.sleep(6)
    st2 = json.loads(state_file.read_text())
    print("backend pid before/after reopening:", st["pid"], st2["pid"])
    assert st2["pid"] == st["pid"] and st2["port"] == st["port"], "a second backend was started instead of reusing the first"
    out = subprocess.run(["node", str(HERE / "bg_cdp.cjs"), "9444"], capture_output=True, text=True, timeout=60).stdout.strip()
    shown = json.loads(out)
    print("the reopened window shows:", shown.get("sessions"))
    assert any(s["running"] for s in shown.get("sessions", [])), "the reopened window does not show the step as running"
    spinning = c.get("/projects").json()
    print("session shows as running:", [s["running"] for s in spinning if s["id"] == pid_b])
    assert [s["running"] for s in spinning if s["id"] == pid_b] == [True]
    wait_for(lambda: run_status(c, pid_b)["status"] != "running", 90, "the step to finish")
    print("step finished while the new window was open; the backend stays (the app is open):", alive(st["pid"]))
    assert alive(st["pid"])

    # ------------------------------------------------------------------ C: close with nothing running
    banner("C. close with nothing running")
    close_window()
    wait_for(lambda: app_processes() == 0, 15, "the app to close")
    wait_for(lambda: not alive(st["pid"]), 15, "the idle backend to exit")
    print("backend exited right after the app closed")

    # ------------------------------------------------------------------ D: the app crashes
    banner(f"D. the app crashes (no goodbye); the backend should leave after about {GRACE}s")
    app = launch()
    st = backend()
    time.sleep(3)
    kill_app()
    t0 = time.time()
    assert alive(st["pid"]), "the backend should still be there right after a crash"
    wait_for(lambda: not alive(st["pid"]), GRACE + 25, "the orphaned idle backend to exit")
    print(f"orphaned backend exited after {time.time() - t0:.0f}s")

finally:
    cleanup()

srv.shutdown()
print("\nBACKGROUND CHECK OK")
