"""Switch a session between providers and run a stage on each, to prove the switch is honoured.
Backend on :8123 (token e2e). Usage: python tests/switch_check.py <session id> <provider> [stage]"""
import json, sys, time
import httpx
c = httpx.Client(base_url="http://127.0.0.1:8123", headers={"Authorization": "Bearer e2e"}, timeout=900)
pid, provider = sys.argv[1], sys.argv[2]
stage = sys.argv[3] if len(sys.argv) > 3 else "council"
st = c.patch(f"/projects/{pid}/session", json={"provider": provider}).json()
print("session provider ->", st["project"]["provider"], "models", st["project"]["model_fast"], st["project"]["model_strong"])
run = c.post(f"/projects/{pid}/{stage}").json()["run_id"]
t0 = time.time()
with c.stream("GET", f"/runs/{run}/events") as r:
    for line in r.iter_lines():
        if line.strip():
            ev = json.loads(line)
            if ev["type"] in ("stage", "end", "note", "note_error", "plan"):
                print(f"[{time.time()-t0:5.1f}s]", ev["type"], str(ev.get("text") or ev.get("status") or ev.get("persona") or ev.get("error") or "")[:100])
runs = c.get(f"/projects/{pid}").json()["runs"]
print("run provider/status:", runs[0]["stage"], runs[0]["status"], runs[0]["error"])
