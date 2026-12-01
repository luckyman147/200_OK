"""Tiny .env loader (no dependency). Real environment variables always win."""
from __future__ import annotations

import os
from pathlib import Path

_loaded = False


def load_env(path: Path | None = None) -> None:
    global _loaded
    if _loaded and path is None:
        return
    _loaded = True
    if path is None:
        _read(Path(__file__).resolve().parents[2] / ".env")
        # Admin secrets (database password, secret key) live OUTSIDE the app folder and are only read when
        # explicitly pointed at, e.g. on the Render server or in dev tooling. Never bundled with the desktop app.
        if os.environ.get("COUNCIL_ADMIN_ENV"):
            _read(Path(os.environ["COUNCIL_ADMIN_ENV"]))
        return
    _read(path)


def _read(f: Path) -> None:
    if not f.is_file():
        return
    for line in f.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip()
        if v[:1] in "\"'" and v[-1:] == v[:1] and len(v) >= 2:
            v = v[1:-1]
        elif " #" in v:
            v = v.split(" #", 1)[0].strip()
        os.environ.setdefault(k.strip(), v)
