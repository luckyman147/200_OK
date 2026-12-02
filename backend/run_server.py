"""Entry point of the packaged backend (built with PyInstaller into council-backend.exe).
Same as `python -m uvicorn app.main:app --host H --port P`, which is what the desktop app runs in development."""
from __future__ import annotations

import argparse
import sys


def selftest() -> int:
    """Checks what usually breaks in a packaged build: data files, the system keyring, and the optional imports."""
    problems = []
    try:
        from app import main, structure  # noqa: F401  (imports every module the server needs)
        if not (structure.DATA / "strict.json").is_file() or not (structure.DATA / "languages" / "python.json").is_file():
            problems.append("bundled data files are missing")
    except Exception as e:  # noqa: BLE001
        problems.append(f"cannot import the app: {e!r}")
    try:
        import keyring
        keyring.set_password("council-selftest", "probe", "ok")
        if keyring.get_password("council-selftest", "probe") != "ok":
            problems.append("keyring read-back failed")
        keyring.delete_password("council-selftest", "probe")
    except Exception as e:  # noqa: BLE001
        problems.append(f"keyring unavailable: {e!r}")
    try:
        from cryptography.hazmat.primitives.asymmetric import x25519
        x25519.X25519PrivateKey.generate()
    except Exception as e:  # noqa: BLE001
        problems.append(f"cryptography unavailable: {e!r}")
    try:
        import httpx  # noqa: F401
    except Exception as e:  # noqa: BLE001
        problems.append(f"httpx unavailable: {e!r}")
    print("SELFTEST " + ("FAILED: " + "; ".join(problems) if problems else "OK"))
    return 1 if problems else 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    import uvicorn
    from app.main import app
    uvicorn.run(app, host=a.host, port=a.port, log_level="info")
    return 0


if __name__ == "__main__":
    sys.exit(main())
