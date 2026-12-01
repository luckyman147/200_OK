"""End-to-end run against a live backend using real CLIs (cheapest models).
Start the backend first:  COUNCIL_TOKEN=e2e COUNCIL_DATA=<tmp> uvicorn app.main:app --port 8123
Then:                     python tests/e2e.py [claude|antigravity|opencode]
"""
import json
import sys
import time

import httpx

BASE = "http://127.0.0.1:8123"
H = {"Authorization": "Bearer e2e"}
provider = sys.argv[1] if len(sys.argv) > 1 else "claude"
c = httpx.Client(base_url=BASE, headers=H, timeout=600)


def follow(run_id, label):
    t0 = time.time()
    last = None
    with c.stream("GET", f"/runs/{run_id}/events") as r:
        for line in r.iter_lines():
            if not line.strip():
                continue
            ev = json.loads(line)
            t = ev["type"]
            if t in ("stage", "queries", "repos", "items", "draft", "note", "note_error", "plan",
                     "rate_limited", "built", "violation", "summary", "end", "log"):
                short = {k: (str(v)[:110]) for k, v in ev.items() if k not in ("i", "t")}
                print(f"  [{label} {time.time()-t0:5.1f}s]", short)
            last = ev
    assert last and last["type"] == "end", "stream ended without end event"
    return last


c.put("/settings", json={"claude_model_strong": "haiku", "max_queries": 2})
pid = c.post("/projects", json={
    "description": "A tool that helps small farmers in rural Tunisia sell produce directly to buyers by SMS.",
    "hours": 24, "team": 2, "provider": provider}).json()["id"]
print("project", pid)

for stage in ("research", "council"):
    r = c.post(f"/projects/{pid}/{stage}")
    r.raise_for_status()
    end = follow(r.json()["run_id"], stage)
    assert end["status"] == "done", f"{stage} failed: {end}"

st = c.get(f"/projects/{pid}").json()
print("items", len(st["items"]), "notes", len(st["notes"]), "plan", st["plan"]["name"], "v", st["version"])
assert st["plan"] and st["notes"]

print("chat ...")
r = c.post(f"/projects/{pid}/plan/chat", json={"message": "Drop the last feature and add price alerts by SMS."})
print(" ", r.status_code, r.json().get("reply") if r.status_code == 200 else r.text[:200])
assert r.status_code == 200

print("approve", c.post(f"/projects/{pid}/approve").json())
r = c.post(f"/projects/{pid}/generate")
r.raise_for_status()
end = follow(r.json()["run_id"], "build")
assert end["status"] == "done", end
print("E2E OK")
