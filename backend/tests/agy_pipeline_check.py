"""Run research + council with Antigravity as the session provider, against a live backend on :8123 (token e2e).
Usage: python tests/agy_pipeline_check.py"""
import json
import time

import httpx

c = httpx.Client(base_url="http://127.0.0.1:8123", headers={"Authorization": "Bearer e2e"}, timeout=900)
c.put("/settings", json={"max_queries": 2, "use_cache": False, "language": "en"})
info = {p["id"]: p for p in c.get("/providers").json()}
print("antigravity in /providers:", info["antigravity"]["installed"], info["antigravity"]["auth"], "check:", info["antigravity"].get("check"))
r = c.post("/providers/antigravity/refresh").json()
print("after Refresh -> check:", r["check"])
assert r["check"] and r["check"]["ok"], r["check"]

pid = c.post("/projects", json={
    "description": "Help restaurants in Tunisia sell leftover meals at a discount before closing time to nearby students.",
    "hours": 24, "provider": "antigravity", "params": {"platform": "Web app", "judging": "Real-world impact"}}).json()["id"]


def follow(run_id, label):
    t0 = time.time()
    with c.stream("GET", f"/runs/{run_id}/events") as resp:
        for line in resp.iter_lines():
            if not line.strip():
                continue
            ev = json.loads(line)
            if ev["type"] in ("stage", "end", "note_error", "plan"):
                print(f"  [{label} {time.time()-t0:5.1f}s]", ev["type"], str(ev.get("text") or ev.get("status") or ev.get("error") or "")[:90])
            last = ev
    assert last["type"] == "end" and last["status"] == "done", last


for stage in ("research", "council"):
    follow(c.post(f"/projects/{pid}/{stage}").json()["run_id"], stage)

st = c.get(f"/projects/{pid}").json()
print("projects found:", len(st["items"]), "| analysed:", sum(1 for i in st["items"] if i["frameworks"]), "| notes:", len(st["notes"]), "| plan:", st["plan"]["name"])
assert st["items"] and st["notes"] and st["plan"]
print("AGY PIPELINE OK")
