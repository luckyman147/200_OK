"""A Docker sandbox for running generated code: install, lint, type check, test, build.

The backend runs these commands, never the model. A phase name picks a fixed command template for the project's stack;
no shell string from a model is ever executed. Each command runs in a throwaway container that
  - sees only the build folder (one bind mount) and two named volumes for dependencies,
  - has no host environment, no Docker socket and no capabilities,
  - has CPU, memory and process limits, and a read-only view of everything but /work and /tmp,
  - has network access only while installing dependencies.
Stop or Cancel kills the docker process tree and removes the container.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from . import db
from .runner import IS_WIN, Cancelled, kill_tree, resolve_exe

IMAGES = {"node": "node:22-slim", "python": "python:3.13-slim"}
IMAGE_MB = {"node": 80, "python": 50}  # rough download sizes, shown before anything is pulled
PHASES = ("install", "lint", "typecheck", "test", "build")
NETWORK_PHASES = {"install"}
TIMEOUTS = {"install": 300, "lint": 180, "typecheck": 180, "test": 180, "build": 180}
LABEL = "council=1"
OUTPUT_CAP = 200_000
TAIL_CHARS = 8000
UID = "1000:1000"
FLAGS = subprocess.CREATE_NO_WINDOW if IS_WIN else 0


class SandboxUnavailable(RuntimeError):
    """Docker cannot be used right now; the message says why, in words for the user."""


# ------------------------------------------------------------------ docker basics
def docker_exe() -> Optional[str]:
    return resolve_exe("docker")


def _quick(argv: list[str], timeout: float = 10) -> tuple[Optional[int], str]:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, creationflags=FLAGS, errors="replace")
        return p.returncode, (p.stdout or "").strip()
    except Exception:  # noqa: BLE001 - not installed, not running or stuck
        return None, ""


def status() -> dict:
    s = db.get_settings()
    out = {"enabled": bool(s.get("sandbox_enabled", True)), "installed": False, "running": False, "version": None, "images": {},
           "sizes_mb": IMAGE_MB}
    exe = docker_exe()
    if not exe:
        return out
    out["installed"] = True
    code, ver = _quick([exe, "version", "--format", "{{.Server.Version}}"])
    if code != 0 or not ver:
        return out
    out["running"], out["version"] = True, ver
    out["images"] = {k: _quick([exe, "image", "inspect", img])[0] == 0 for k, img in IMAGES.items()}
    return out


def require(stack: str) -> str:
    """The docker executable, or SandboxUnavailable saying what is missing."""
    st = status()
    if not st["enabled"]:
        raise SandboxUnavailable("The sandbox is switched off in Settings.")
    if not st["installed"]:
        raise SandboxUnavailable("Docker is not installed, so the generated code cannot be tested.")
    if not st["running"]:
        raise SandboxUnavailable("Docker is not running. Start Docker Desktop to test the generated code.")
    if not st["images"].get(stack):
        raise SandboxUnavailable(f"The {stack} sandbox image is not downloaded yet. Open Settings, then Diagnostics, and press Prepare sandbox.")
    return docker_exe() or "docker"


# --------------------------------------------------------------------- image pull
PULL: dict = {"state": "idle", "kinds": [], "log": [], "error": None}
_pull_lock = threading.Lock()


def start_pull(kinds: list[str]) -> bool:
    """Download the base images. Only ever started by an explicit click; returns False when one is already running."""
    kinds = [k for k in kinds if k in IMAGES]
    exe = docker_exe()
    if not exe or not kinds:
        raise SandboxUnavailable("Docker is not installed.")
    with _pull_lock:
        if PULL["state"] == "running":
            return False
        PULL.update(state="running", kinds=kinds, log=[], error=None)

    def work():
        try:
            for k in kinds:
                p = subprocess.Popen([exe, "pull", IMAGES[k]], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=FLAGS)
                assert p.stdout is not None
                for raw in p.stdout:
                    PULL["log"] = (PULL["log"] + [raw.decode("utf-8", errors="replace").rstrip()])[-30:]
                if p.wait() != 0:
                    raise RuntimeError(f"Could not download {IMAGES[k]}.")
            PULL["state"] = "done"
        except Exception as e:  # noqa: BLE001
            PULL.update(state="error", error=str(e)[:200])

    threading.Thread(target=work, daemon=True, name="sandbox-pull").start()
    return True


# ------------------------------------------------------------------ what to run
def detect_stack(workdir: str | Path) -> Optional[str]:
    w = Path(workdir)
    if (w / "package.json").exists():
        return "node"
    if (w / "requirements.txt").exists() or (w / "pyproject.toml").exists() or any(w.glob("*.py")) or (w / "tests").is_dir():
        return "python"
    return None


def _node_scripts(w: Path) -> tuple[dict, set]:
    try:
        pkg = json.loads((w / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, set()
    deps = set(pkg.get("dependencies", {})) | set(pkg.get("devDependencies", {}))
    return pkg.get("scripts", {}) or {}, deps


def plan_phases(workdir: str | Path, stack: str) -> dict[str, list[list[str]]]:
    """phase -> ordered steps (argv lists run inside the container). A phase the project has no way to run is left out."""
    w = Path(workdir)
    out: dict[str, list[list[str]]] = {}
    if stack == "node":
        scripts, deps = _node_scripts(w)
        out["install"] = [["npm", "install", "--no-audit", "--no-fund", "--loglevel=error"]]
        if "lint" in scripts:
            out["lint"] = [["npm", "run", "lint"]]
        if (w / "tsconfig.json").exists() and "typescript" in deps:
            out["typecheck"] = [["npx", "--no-install", "tsc", "--noEmit"]]
        if "test" in scripts and "no test specified" not in scripts["test"]:
            out["test"] = [["npm", "test"]]
        if "build" in scripts:
            out["build"] = [["npm", "run", "build"]]
    elif stack == "python":
        has_req = (w / "requirements.txt").exists()
        py = "/work/.venv/bin/python" if has_req else "python"
        if has_req:
            out["install"] = [["python", "-m", "venv", "/work/.venv"], ["/work/.venv/bin/pip", "install", "-r", "requirements.txt"]]
        out["typecheck"] = [[py, "-m", "compileall", "-q", "."]]
        if (w / "tests").is_dir() or any(w.glob("test_*.py")):
            out["test"] = [[py, "-m", "pytest", "-q"]]
    return {p: out[p] for p in PHASES if p in out}


def volume_names(workdir: str | Path, stack: str) -> dict[str, str]:
    """container path -> named volume. Dependencies live in volumes so they never fill the build folder."""
    key = hashlib.sha1(str(workdir).lower().encode()).hexdigest()[:10]
    return {"/work/node_modules": f"council-nm-{key}"} if stack == "node" else {"/work/.venv": f"council-venv-{key}"}


def build_argv(exe: str, name: str, workdir: str | Path, stack: str, step: list[str], *, network: bool, memory: str = "2g",
               cpus: float = 2) -> list[str]:
    """The docker command for one step. The only host path in it is the build folder."""
    argv = [exe, "run", "--rm", "--name", name, "--label", LABEL,
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--cpus", str(cpus), "--memory", memory, "--pids-limit", "256",
            "--user", UID, "--tmpfs", "/tmp:rw,size=512m",
            "--network", "bridge" if network else "none",
            "-v", f"{workdir}:/work"]
    for cpath, vol in volume_names(workdir, stack).items():
        argv += ["-v", f"{vol}:{cpath}"]
    argv += ["-w", "/work", "-e", "HOME=/tmp", "-e", "CI=true", "-e", "npm_config_cache=/tmp/.npm",
             "-e", "PIP_CACHE_DIR=/tmp/.pip", "-e", "PIP_DISABLE_PIP_VERSION_CHECK=1", "-e", "PYTHONDONTWRITEBYTECODE=1",
             IMAGES[stack], *step]
    return argv


# ------------------------------------------------------------------ running things
def _remove_container(name: str) -> None:
    exe = docker_exe()
    if exe:
        _quick([exe, "rm", "-f", name], timeout=15)


def _exec(argv: list[str], name: str, cancel: Optional[threading.Event], timeout: float,
          on_line: Optional[Callable[[str], None]] = None) -> dict:
    """Run one command: merged output, capped size, killed on cancel or timeout (the container is removed too)."""
    flags = (subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW) if IS_WIN else 0
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=flags)
    state = {"cancelled": False, "timed_out": False}
    done = threading.Event()

    def watchdog():
        t0 = time.time()
        while not done.is_set():
            if cancel is not None and cancel.is_set():
                state["cancelled"] = True
                break
            if time.time() - t0 >= timeout:
                state["timed_out"] = True
                break
            done.wait(0.25)
        if state["cancelled"] or state["timed_out"]:
            kill_tree(proc)
            _remove_container(name)

    threading.Thread(target=watchdog, daemon=True).start()
    lines: list[str] = []
    size = 0
    truncated = False
    t0 = time.time()
    try:
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            size += len(line) + 1
            if size > OUTPUT_CAP:
                truncated = True
                continue
            lines.append(line)
            if on_line:
                on_line(line)
    finally:
        if proc.poll() is None:
            kill_tree(proc)
        proc.wait()
        done.set()
    if state["cancelled"]:
        _remove_container(name)
        raise Cancelled("stopped")
    return {"code": proc.returncode, "log": "\n".join(lines), "truncated": truncated, "timed_out": state["timed_out"],
            "seconds": round(time.time() - t0, 1)}


def _ensure_volumes(exe: str, workdir: str | Path, stack: str, cancel) -> None:
    """New named volumes belong to root. Hand them to the sandbox user once, offline, with only the chown capability."""
    for cpath, vol in volume_names(workdir, stack).items():
        _exec([exe, "run", "--rm", "--label", LABEL, "--network", "none", "--user", "0", "--cap-drop", "ALL", "--cap-add", "CHOWN",
               "--security-opt", "no-new-privileges", "-v", f"{vol}:/v", IMAGES[stack], "chown", "-R", UID, "/v"],
              f"council-vol-{vol[-10:]}", cancel, 60)


def run_phase(workdir: str | Path, stack: str, phase: str, *, cancel: Optional[threading.Event] = None, key: str = "run",
              on_line: Optional[Callable[[str], None]] = None) -> dict:
    """Run one phase (install, lint, typecheck, test or build). Only the fixed templates in plan_phases can run."""
    if phase not in PHASES or stack not in IMAGES:
        raise ValueError("That phase cannot be run.")
    steps = plan_phases(workdir, stack).get(phase)
    if not steps:
        return {"phase": phase, "ok": True, "skipped": True, "code": 0, "seconds": 0, "log": "", "tail": "", "truncated": False, "timed_out": False}
    exe = require(stack)
    s = db.get_settings()
    if phase == "install":
        _ensure_volumes(exe, workdir, stack, cancel)
    logs: list[str] = []
    total = 0.0
    code = 0
    timed_out = truncated = False
    for i, step in enumerate(steps):
        name = f"council-{key}-{phase}-{i}"
        argv = build_argv(exe, name, workdir, stack, step, network=phase in NETWORK_PHASES,
                          memory=str(s.get("sandbox_memory", "2g")), cpus=float(s.get("sandbox_cpus", 2)))
        r = _exec(argv, name, cancel, TIMEOUTS[phase], on_line)
        logs.append(r["log"])
        total += r["seconds"]
        code, timed_out, truncated = r["code"], r["timed_out"], truncated or r["truncated"]
        if r["code"] != 0 or r["timed_out"]:
            break
    log = "\n".join(x for x in logs if x)
    if timed_out:
        log += f"\nTimed out after {TIMEOUTS[phase]} seconds."
    return {"phase": phase, "ok": code == 0 and not timed_out, "skipped": False, "code": code, "seconds": round(total, 1),
            "log": log, "tail": log[-TAIL_CHARS:], "truncated": truncated, "timed_out": timed_out}


# ------------------------------------------------------------------ housekeeping
def cleanup_leftovers() -> int:
    """Remove containers an earlier run left behind (a crash or a closed app). Best effort."""
    exe = docker_exe()
    if not exe:
        return 0
    code, ids = _quick([exe, "ps", "-aq", "--filter", f"label={LABEL}"])
    found = ids.split() if code == 0 and ids else []
    if found:
        _quick([exe, "rm", "-f", *found], timeout=30)
    return len(found)


def remove_volumes(workdir: str | Path) -> None:
    exe = docker_exe()
    if not exe:
        return
    for stack in IMAGES:
        for vol in volume_names(workdir, stack).values():
            _quick([exe, "volume", "rm", "-f", vol], timeout=20)
