"""Run only the research stage against live GitHub and print what the left-hand panel will show.
Start the backend first (see e2e.py), then:  python tests/research_check.py [claude|antigravity|opencode]
"""
import json
import sys
import time

import httpx

c = httpx.Client(base_url="http://127.0.0.1:8123", headers={"Authorization": "Bearer e2e"}, timeout=600)
provider = sys.argv[1] if len(sys.argv) > 1 else "claude"
c.put("/settings", json={"claude_model_strong": "haiku", "max_queries": 2, "use_cache": False})
pid = c.post("/projects", json={
    "description": "A tool that helps small farmers in rural Tunisia sell produce directly to buyers by SMS.",
    "hours": 24, "provider": provider,
    "params": {"platform": "web", "judging": "Innovation", "level": "Intermediate"}}).json()["id"]
run = c.post(f"/projects/{pid}/research").json()["run_id"]
t0 = time.time()
with c.stream("GET", f"/runs/{run}/events") as r:
    for line in r.iter_lines():
        if line.strip():
            ev = json.loads(line)
            if ev["type"] in ("stage", "end", "log"):
                print(f"[{time.time()-t0:5.1f}s]", ev["type"], ev.get("text") or ev.get("status"), ev.get("error") or "")
items = c.get(f"/projects/{pid}").json()["items"]
print(f"\n{len(items)} projects")
for i in items:
    print(f"\n== {i['repo']}  ★{i['stars']}  {i['meta'].get('language')}  deps={len(i['meta'].get('deps', []))}")
    print("   summary:", i["summary"][:110])
    for f in i["frameworks"]:
        print("   framework:", f["name"], "-", f["usage"][:80])
    print("   advantages:", i["advantages"])
    print("   missing:", i["missing"])
    print("   gap:", i["gap"][:110])
analysed = [i for i in items if i["frameworks"]]
print(f"\nanalysed {len(analysed)}/{len(items)}")
assert items and analysed, "research produced no analysed items"
print("RESEARCH OK")
