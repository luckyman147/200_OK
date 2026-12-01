"""Run provider CLIs safely on Windows and POSIX.

- Prompts go through stdin (or a temp file), never argv, so cmd.exe quoting and
  the ~8k command-line limit cannot corrupt them.
- npm ".cmd" shims are resolved to the real executable when possible.
- Cancelling or timing out kills the whole process tree.
- Plain threads, not asyncio subprocesses: they work under any uvicorn event loop.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import threading
from collections import deque
from pathlib import Path
from typing import Iterator, Optional

IS_WIN = sys.platform == "win32"


class ProcError(RuntimeError):
    def __init__(self, message: str, code: Optional[int] = None, stderr: str = ""):
        super().__init__(message)
        self.code = code
        self.stderr = stderr


class ProviderError(RuntimeError):
    """An error from an API provider, already written for the user to read."""


class Cancelled(RuntimeError):
    pass


def resolve_exe(name: str) -> Optional[str]:
    """Find a CLI. If it is an npm .cmd shim wrapping a native .exe, return the .exe."""
    found = shutil.which(name)
    if not found:
        return None
    if IS_WIN and found.lower().endswith(".cmd"):
        try:
            text = Path(found).read_text(encoding="utf-8", errors="ignore")
            m = re.search(r'"%dp0%\\([^"]+?\.exe)"', text)
            if m:
                exe = Path(found).parent / m.group(1)
                if exe.exists():
                    return str(exe)
        except OSError:
            pass
    return found


def kill_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        if IS_WIN:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        else:
            proc.kill()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def run_stream(
    argv: list[str],
    *,
    stdin_text: Optional[str] = None,
    cwd: Optional[str] = None,
    cancel: Optional[threading.Event] = None,
    timeout: Optional[float] = None,
    env: Optional[dict] = None,
) -> Iterator[str]:
    """Yield stdout lines. Raises ProcError on a non-zero exit and Cancelled on cancel."""
    flags = 0
    if IS_WIN:
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    full_env = {**os.environ, **(env or {})}
    full_env.setdefault("PYTHONIOENCODING", "utf-8")
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=cwd,
        env=full_env,
        creationflags=flags,
    )
    state = {"cancelled": False, "timed_out": False}
    err_tail: deque[str] = deque(maxlen=40)

    def feed():
        try:
            assert proc.stdin is not None
            proc.stdin.write(stdin_text.encode("utf-8"))
            proc.stdin.close()
        except Exception:
            pass

    def drain():
        assert proc.stderr is not None
        for raw in proc.stderr:
            err_tail.append(raw.decode("utf-8", errors="replace").rstrip())

    def watchdog():
        waited = 0.0
        while proc.poll() is None:
            if cancel is not None and cancel.is_set():
                state["cancelled"] = True
                kill_tree(proc)
                return
            if timeout is not None and waited >= timeout:
                state["timed_out"] = True
                kill_tree(proc)
                return
            threading.Event().wait(0.25)
            waited += 0.25

    if stdin_text is not None:
        threading.Thread(target=feed, daemon=True).start()
    threading.Thread(target=drain, daemon=True).start()
    threading.Thread(target=watchdog, daemon=True).start()

    try:
        assert proc.stdout is not None
        for raw in proc.stdout:
            yield raw.decode("utf-8", errors="replace").rstrip("\r\n")
    finally:
        if proc.poll() is None:
            kill_tree(proc)
        proc.wait()

    if state["cancelled"]:
        raise Cancelled("stopped")
    if state["timed_out"]:
        raise ProcError("timed out", proc.returncode, "\n".join(err_tail))
    if proc.returncode != 0:
        raise ProcError(
            f"exited with code {proc.returncode}", proc.returncode, "\n".join(err_tail)
        )


def run_text(argv: list[str], **kw) -> str:
    return "\n".join(run_stream(argv, **kw))
