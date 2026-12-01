"""Throwaway smoke test for the subprocess layer. Run: python tests/smoke_cli.py
Uses the real claude CLI with the cheapest model. Checks:
  1. nasty prompt (quotes, newline, &, %, 12k chars) round-trips through stdin
  2. empty-string argv values survive
  3. cancel kills the process tree (no orphan claude.exe left running)
"""
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.runner import Cancelled, resolve_exe, run_stream  # noqa: E402

exe = resolve_exe("claude")
print("claude resolves to:", exe)
BASE = [exe, "-p", "--output-format", "stream-json", "--verbose", "--model", "haiku",
        "--tools", "", "--setting-sources", "", "--strict-mcp-config"]

nasty = 'Say "hi" & echo %PATH% \'quoted\' ^caret |pipe <angle>\nsecond line\n' + ("lorem ipsum " * 1000)
nasty += "\nTASK: reply with only the single word PINEAPPLE-42 and nothing else."
result = None
for line in run_stream(BASE, stdin_text=nasty, timeout=120):
    try:
        o = json.loads(line)
    except ValueError:
        continue
    if o.get("type") == "result":
        result = o.get("result")
print("round trip result:", repr(result))
assert result and "PINEAPPLE-42" in result, "nasty prompt did not round-trip"

def claude_count():
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq claude.exe", "/NH"],
                         capture_output=True, text=True).stdout
    return out.count("claude.exe")

before = claude_count()
cancel = threading.Event()
threading.Timer(3, cancel.set).start()
try:
    for _ in run_stream(BASE, stdin_text="Count slowly from 1 to 500, one number per line.",
                        cancel=cancel, timeout=60):
        pass
    print("WARNING: finished before cancel (fast run)")
except Cancelled:
    print("cancelled as expected")
time.sleep(1.5)
after = claude_count()
print("claude.exe before/after cancel:", before, after)
assert after <= before, "orphan process left behind"
print("SMOKE OK")
