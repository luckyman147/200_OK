import os
import sys
import tempfile
from pathlib import Path

_tmp = tempfile.mkdtemp(prefix="council-test-")
os.environ["COUNCIL_DATA"] = _tmp
os.environ["COUNCIL_TOKEN"] = "t0k"
os.environ["COUNCIL_NO_WARMUP"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import jsonpatch  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import db, pipeline  # noqa: E402
from app.main import app  # noqa: E402
from app.runs import Run  # noqa: E402
from app.schema import LLMJsonError, Plan, extract_json, parse_model  # noqa: E402

AUTH = {"Authorization": "Bearer t0k"}
PLAN = {"name": "FarmSMS", "pitch": "Sell by text.", "features": [{"title": "SMS orders", "priority": "must"}]}


def test_extract_json_handles_fences_and_chatter():
    text = 'Sure! ```json\n{"a": {"b": "}"}, "c": 1}\n``` hope that helps'
    assert extract_json(text) == '{"a": {"b": "}"}, "c": 1}'


def test_extract_json_truncated_raises():
    with pytest.raises(LLMJsonError):
        extract_json('{"a": 1, "b": ')


def test_parse_model_reports_field_errors():
    with pytest.raises(LLMJsonError) as e:
        parse_model(Plan, '{"name": "x"}')
    assert "pitch" in str(e.value)


def test_patch_roundtrip():
    old = Plan(**PLAN).model_dump()
    new = dict(old, name="FarmSMS 2")
    patch = jsonpatch.make_patch(old, new).patch
    assert patch == [{"op": "replace", "path": "/name", "value": "FarmSMS 2"}]


def test_fit_anchor_snaps_to_real_text():
    draft = "Farmers send a text. Buyers see a simple page."
    assert pipeline._fit_anchor("Farmers send a text", draft) == "Farmers send a text"
    assert pipeline._fit_anchor("farmers SEND a text", draft) == "Farmers send a text"
    assert pipeline._fit_anchor("buyers browse page", draft) in draft


def test_settings_roundtrip_ignores_unknown_keys():
    db.init()
    out = db.set_settings({"max_queries": 3, "evil": 1})
    assert out["max_queries"] == 3 and "evil" not in out


def test_onboarding_settings_roundtrip():
    db.init()
    out = db.set_settings({
        "onboarding_done": True,
        "profile_pseudo": "iyed",
        "profile_avatar": "preset:rocket",
        "engineering_field": "Full-stack",
        "preferred_stack": ["React", "TypeScript", "FastAPI"],
        "project_types": ["Hackathon MVP"],
        "notifications_enabled": False,
    })
    assert out["onboarding_done"] is True
    assert out["profile_pseudo"] == "iyed"
    assert out["preferred_stack"] == ["React", "TypeScript", "FastAPI"]
    assert out["notifications_enabled"] is False


def test_monitor_folder_stats_and_activity(tmp_path):
    from app import monitor
    db.init()
    (tmp_path / "app.py").write_text("print('hi')", encoding="utf-8")
    db.x("INSERT INTO projects(id, name, description, status, provider, build_dir, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?)",
         ("p-mon", "Demo", "Build a demo", "building", "claude", str(tmp_path), 1.0, 2.0))
    stats = monitor.scan_project_folder("p-mon")
    assert stats["exists"] is True and stats["file_count"] == 1 and "app.py" in stats["recent_files"]
    act = monitor.build_local_activity()
    assert act["session_name"] == "Demo" and act["provider"] == "claude"


def test_monitor_recommend_unpacks_tuples_and_applies_guards(monkeypatch, tmp_path):
    from app import monitor, providers
    db.init()
    db.x("INSERT INTO projects(id, name, description, status, provider, build_dir, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?)",
         ("p-rec", "Farm", "Help small farms", "new", "claude", str(tmp_path), 1.0, 2.0))
    class FakeProv:
        def stream(self, *a, **kw):
            yield ("delta", "1. Build MVP. ")
            yield ("final", "1. Build MVP. Avoid rm -rf /.")
    monkeypatch.setattr(providers, "get", lambda _pid: FakeProv())
    res = monitor.recommend_next_steps("p-rec", {"time_left": "24:00:00", "guards": ["no_destructive_cmds"]})
    assert "Build MVP" in res["recommendation"] and "rm -rf" not in res["recommendation"]


def test_token_saver_tier_routing():
    from app import pipeline
    db.init()
    db.set_settings({"token_saver": True})
    assert pipeline.tier_for("synthesis") == "fast"
    assert pipeline.tier_for("tasks") == "fast"
    db.set_settings({"token_saver": False})
    assert pipeline.tier_for("synthesis") == "strong"
    assert pipeline.tier_for("tasks") == "strong"


def test_path_guard_flags_escape(tmp_path):
    root = tmp_path / "build"
    root.mkdir()
    (root / "ok.txt").write_text("hi")
    run = Run("p", "generate", "claude")
    seen, violation = {}, {"hit": False}
    pipeline._emit_new(run, root, os.path.realpath(root), seen, violation, {"stop_on_escape": True})
    assert "ok.txt" in seen and not violation["hit"]
    types = [e["type"] for e in run.events]
    assert types == ["file"]


def test_api_requires_token_and_creates_project():
    with TestClient(app) as c:
        assert c.get("/health").status_code == 200
        assert c.get("/projects").status_code == 401
        r = c.post("/projects", json={"description": "too short"}, headers=AUTH)
        assert r.status_code == 400
        r = c.post("/projects", json={"description": "Help farmers sell directly to buyers"}, headers=AUTH)
        pid = r.json()["id"]
        st = c.get(f"/projects/{pid}", headers=AUTH).json()
        assert st["project"]["status"] == "new" and st["plan"] is None
        # approving without a plan is refused with a readable message
        r = c.post(f"/projects/{pid}/approve", headers=AUTH)
        assert r.status_code == 400 and "plan" in r.json()["detail"].lower()


def test_approve_creates_empty_folder_and_restore_adds_version():
    with TestClient(app) as c:
        pid = c.post("/projects", json={"description": "Help farmers sell directly to buyers"},
                     headers=AUTH).json()["id"]
        pipeline.add_plan_version(pid, Plan(**PLAN), "council")
        r = c.post(f"/projects/{pid}/approve", json={"force": True}, headers=AUTH).json()  # an older-format plan
        d = Path(r["build_dir"])
        assert d.exists() and not any(d.iterdir())
        r2 = c.post(f"/projects/{pid}/plan/chat", json={"message": "x"}, headers=AUTH)
        assert r2.status_code == 400  # approved plans are locked


def _new_session(c, **extra):
    r = c.post("/projects", json={"description": "Help farmers sell directly to buyers", **extra}, headers=AUTH)
    assert r.status_code == 200
    return r.json()["id"]


def test_describe_params_are_stored_and_reach_the_prompt_brief():
    with TestClient(app) as c:
        pid = _new_session(c, params={"platform": "Mobile app", "skills": ["Frontend", "AI and data"],
                                      "judging": "Innovation", "constraints": ""})
        st = c.get(f"/projects/{pid}", headers=AUTH).json()["project"]
        assert st["params"]["platform"] == "Mobile app"
        text = pipeline._brief_text(pipeline.project_row(pid))
        assert "Target platform: Mobile app" in text and "Team strengths: Frontend, AI and data" in text
        assert "Constraints" not in text  # empty values are left out
        assert "team size" not in text.lower()


def test_session_model_override_and_validation():
    with TestClient(app) as c:
        pid = _new_session(c, provider="claude")
        r = c.patch(f"/projects/{pid}/session", json={"model_fast": "opus", "model_strong": "sonnet"}, headers=AUTH)
        assert r.status_code == 200 and r.json()["project"]["model_fast"] == "opus"
        prov = pipeline.providers.get("claude")
        p = pipeline.project_row(pid)
        assert pipeline._model_for(p, prov, "fast") == "opus" and pipeline._model_for(p, prov, "strong") == "sonnet"
        # empty string clears the override back to the Settings default
        r = c.patch(f"/projects/{pid}/session", json={"model_fast": ""}, headers=AUTH)
        assert r.json()["project"]["model_fast"] is None
        r = c.patch(f"/projects/{pid}/session", json={"provider": "nope"}, headers=AUTH)
        assert r.status_code == 400
        r = c.patch(f"/projects/{pid}/session", json={"name": "  Farm app  "}, headers=AUTH)
        assert r.json()["project"]["name"] == "Farm app"
        assert c.patch("/projects/missing/session", json={}, headers=AUTH).status_code == 404


def test_session_list_reports_running_and_switch_is_blocked_while_running():
    from app import runs as runs_mod
    with TestClient(app) as c:
        pid = _new_session(c)
        row = next(x for x in c.get("/projects", headers=AUTH).json() if x["id"] == pid)
        assert row["running"] is False
        run = runs_mod.Run(pid, "research", "claude")
        runs_mod.RUNS[run.id] = run
        try:
            row = next(x for x in c.get("/projects", headers=AUTH).json() if x["id"] == pid)
            assert row["running"] is True and row["stage"] == "research"
            r = c.patch(f"/projects/{pid}/session", json={"model_fast": "haiku"}, headers=AUTH)
            assert r.status_code == 409
        finally:
            run.status = "done"


# ------------------------------------------------------------- selection and re-research
def _item(repo, **kw):
    return {"repo": repo, "url": f"https://github.com/{repo}", "stars": kw.get("stars", 1), "stack": "x", "gap": "g",
            "summary": "s", "frameworks": [{"name": "React", "usage": "ui"}], "advantages": ["a"], "missing": ["m"],
            "meta": {"language": "JS", "analysed": True}}


def _repos(pid):
    return {r["repo"]: bool(r["selected"]) for r in db.q("SELECT repo, selected FROM research_items WHERE project_id=?", (pid,))}


def test_first_research_selects_everything_and_later_rounds_keep_only_selected():
    with TestClient(app) as c:
        pid = _new_session(c)
        pipeline._store_items(pid, [_item("a/x"), _item("b/y"), _item("c/z")])
        assert _repos(pid) == {"a/x": True, "b/y": True, "c/z": True}
        # the user keeps a/x only
        c.put(f"/projects/{pid}/research/selection", json={"repos": ["b/y", "c/z"], "selected": False}, headers=AUTH)
        assert _repos(pid) == {"a/x": True, "b/y": False, "c/z": False}
        # a second round: a/x stays untouched, the dropped ones go, new finds are offered unselected
        pipeline._store_items(pid, [_item("d/w"), _item("e/v")])
        assert _repos(pid) == {"a/x": True, "d/w": False, "e/v": False}
        gone = {r["repo"] for r in db.q("SELECT repo FROM research_dismissed WHERE project_id=?", (pid,))}
        assert gone == {"b/y", "c/z"}


def test_clearing_the_selection_then_researching_again_replaces_everything():
    with TestClient(app) as c:
        pid = _new_session(c)
        pipeline._store_items(pid, [_item("a/x"), _item("b/y")])
        c.put(f"/projects/{pid}/research/selection", json={"selected": False}, headers=AUTH)  # all
        assert _repos(pid) == {"a/x": False, "b/y": False}
        pipeline._store_items(pid, [_item("c/z")])
        assert _repos(pid) == {"c/z": True}  # nothing was kept, so the new find starts selected


def test_council_only_sees_selected_projects():
    with TestClient(app) as c:
        pid = _new_session(c)
        pipeline._store_items(pid, [_item("a/x"), _item("b/y")])
        c.put(f"/projects/{pid}/research/selection", json={"repos": ["b/y"], "selected": False}, headers=AUTH)
        blob = pipeline._research_blob(pid)
        assert "a/x" in blob and "b/y" not in blob
        c.put(f"/projects/{pid}/research/selection", json={"selected": False}, headers=AUTH)
        assert "chose not to use" in pipeline._research_blob(pid)
        items = c.get(f"/projects/{pid}", headers=AUTH).json()["items"]
        assert all(i["selected"] is False for i in items)


def test_research_again_keeps_selected_and_never_resurfaces_dropped_projects(monkeypatch):
    from app import research
    from app.runs import Run
    from app.schema import Queries, RepoSummary, Summaries

    with TestClient(app) as c:
        pid = _new_session(c)
        pipeline._store_items(pid, [_item("a/x"), _item("b/y")])
        c.put(f"/projects/{pid}/research/selection", json={"repos": ["b/y"], "selected": False}, headers=AUTH)

        def gh(name, stars):
            return {"full_name": name, "url": f"https://github.com/{name}", "stars": stars, "description": "", "language": "Go",
                    "topics": [], "pushed_at": "", "forks": 0, "open_issues": 0, "license": ""}

        monkeypatch.setattr(research, "search_repos", lambda q, per_page=6: [gh("a/x", 90), gh("b/y", 80), gh("c/z", 70), gh("d/w", 60)])
        monkeypatch.setattr(research, "fetch_manifests", lambda n: {})
        monkeypatch.setattr(research, "readme_excerpt", lambda n, limit=0: "")
        prompts = []

        def fake_ask(run, label, prov, prompt, **kw):
            prompts.append(prompt)
            if kw.get("model") is Queries:
                return Queries(queries=["q"])
            names = [ln.split()[1] for ln in prompt.splitlines() if ln.startswith("REPO ")]
            return Summaries(items=[RepoSummary(repo=n, advantages=["ok"]) for n in names])

        class FakeProv:
            id = "claude"

        monkeypatch.setattr(pipeline, "ask", fake_ask)
        monkeypatch.setattr(pipeline, "_provider_for", lambda p: FakeProv())
        run = Run(pid, "research", "claude")
        pipeline.run_research(run, refresh=True)

        assert _repos(pid) == {"a/x": True, "c/z": False, "d/w": False}
        analysed_prompt = next(p for p in prompts if "REPO " in p)
        assert "REPO c/z" in analysed_prompt and "REPO a/x" not in analysed_prompt and "REPO b/y" not in analysed_prompt
        assert "already found" in prompts[0] and "a/x" in prompts[0]


def test_editing_the_brief_any_time():
    from app import runs as runs_mod
    with TestClient(app) as c:
        pid = _new_session(c, params={"platform": "Web app"})
        r = c.patch(f"/projects/{pid}/brief", json={"description": "short"}, headers=AUTH)
        assert r.status_code == 400
        r = c.patch(f"/projects/{pid}/brief", headers=AUTH,
                    json={"description": "Help farmers sell directly to buyers by SMS", "hours": 48,
                          "params": {"platform": "Mobile app", "level": "Advanced"}})
        p = r.json()["project"]
        assert p["description"].endswith("by SMS") and p["hours"] == 48 and p["params"]["platform"] == "Mobile app"
        assert p["brief_updated_at"] is not None
        assert "Target platform: Mobile app" in pipeline._brief_text(pipeline.project_row(pid))
        run = runs_mod.Run(pid, "council", "claude")
        runs_mod.RUNS[run.id] = run
        try:
            assert c.patch(f"/projects/{pid}/brief", json={"hours": 12}, headers=AUTH).status_code == 409
        finally:
            run.status = "done"
        assert c.patch("/projects/nope/brief", json={"hours": 12}, headers=AUTH).status_code == 404


def test_research_says_so_when_github_cannot_be_reached(monkeypatch):
    from app import research
    from app.runs import Run
    from app.schema import Queries

    with TestClient(app) as c:
        pid = _new_session(c)

        def boom(q, per_page=6):
            raise OSError("[Errno 11001] getaddrinfo failed")

        class FakeProv:
            id = "claude"

        monkeypatch.setattr(research, "search_repos", boom)
        monkeypatch.setattr(pipeline, "ask", lambda *a, **k: Queries(queries=["a", "b"]))
        monkeypatch.setattr(pipeline, "_provider_for", lambda p: FakeProv())
        run = Run(pid, "research", "claude")
        pipeline.run_research(run)
        assert any(e["type"] == "net_error" for e in run.events)
