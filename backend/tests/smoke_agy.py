"""Real Antigravity calls through the adapter. Run: python tests/smoke_agy.py
Checks: verify(), a nasty prompt (quotes, newline, & % ^, Arabic, 6k characters), a JSON-only reply,
the models list, a parallel pair of calls, and a small file-writing build.
"""
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

os.environ["COUNCIL_DATA"] = tempfile.mkdtemp(prefix="agy-smoke-")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import db, providers  # noqa: E402
from app.pipeline import ask  # noqa: E402
from app.schema import Queries  # noqa: E402

db.init()
agy = providers.get("antigravity")
assert agy.detect()["installed"], "agy not found"


def timed(label, fn):
    t = time.time()
    out = fn()
    print(f"{label}: {time.time() - t:.1f}s")
    return out


v = timed("verify", agy.verify)
print("  ->", v)
assert v["ok"], v

nasty = ('Say "hi" & echo %PATH% \'quoted\' ^caret |pipe <angle>\nsecond line\nمرحبا بالعالم\n' + ("lorem ipsum " * 500) +
         "\nTASK: reply with only the single word PINEAPPLE-42 and nothing else.")
out = timed("nasty prompt", lambda: [r[0] for k, *r in agy.stream(nasty, cwd=str(db.DATA_DIR)) if k == "final"][0])
print("  ->", repr(out))
assert "PINEAPPLE-42" in out

q = timed("JSON reply via ask()", lambda: ask(None, "q", agy, 'Suggest two GitHub search queries about food waste. Reply with ONLY JSON: {"queries": ["a", "b"]}',
                                              cwd=str(db.DATA_DIR), model=Queries, localise=False))
print("  ->", q.queries)
assert len(q.queries) >= 1

m = timed("models", agy.models)
print("  ->", len(m["models"]), "models, e.g.", [x["id"] for x in m["models"][:3]])
assert m["models"]

results = []
def worker(n):
    results.append([r[0] for k, *r in agy.stream(f"Reply with only the number {n}.", cwd=str(db.DATA_DIR)) if k == "final"][0])
t0 = time.time()
threads = [threading.Thread(target=worker, args=(n,)) for n in (7, 8)]
[th.start() for th in threads]; [th.join() for th in threads]
print(f"two parallel calls: {time.time() - t0:.1f}s ->", sorted(results))
assert sorted(r.strip(".") for r in results) == ["7", "8"]

work = Path(tempfile.mkdtemp(prefix="agy-build-"))
logs = []
def build():
    for k, *r in agy.stream("Create hello.txt containing exactly: hi there. Then create src/app.js containing: console.log(1). "
                            "Use your file tools. Reply with the single word done.", cwd=str(work), mode="build", tier="strong"):
        if k == "log":
            logs.append(r[0])
timed("build", build)
print("  tool log:", logs)
assert (work / "hello.txt").read_text().strip() == "hi there" and (work / "src" / "app.js").exists()

leftover = list((db.DATA_DIR / "agy").glob("home-*"))
print("private homes left behind:", len(leftover))
assert not leftover
print("SMOKE OK")
