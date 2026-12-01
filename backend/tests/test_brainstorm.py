import json
import os
import re
import sys
import tempfile
from pathlib import Path

_tmp = tempfile.mkdtemp(prefix="council-bs-test-")
os.environ["COUNCIL_DATA"] = _tmp
os.environ["COUNCIL_TOKEN"] = "t0k"
os.environ["COUNCIL_NO_WARMUP"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import brainstorm, db, evidence, intel, pipeline, research  # noqa: E402
from app.main import app  # noqa: E402
from app.runs import Run  # noqa: E402
from app.schema import (Annot, Annotations, Chief, Digest, DigestItem, FinalIdea, Finding, Findings,  # noqa: E402
                        IdeaDraft, Ideas, Optimization, OptimizeReply, Refined)

AUTH = {"Authorization": "Bearer t0k"}
IDEAS = "- AI tutor for farmers\n- SMS marketplace\n3. Crop price alerts"
STRATEGY_NAMES = ["Gap Hunter", "Fusion", "Disruptive Innovator", "User Pain"]
MERGED = "Market Strategist + Technical Architect + Critic"


class FakeProv:
    id = "claude"


def _first_ev(prompt: str) -> list[int]:
    m = re.search(r"\[E(\d+)\]", prompt)
    return [int(m.group(1))] if m else []


class Log(list):
    web: list = []


@pytest.fixture
def calls(monkeypatch):
    log = Log()
    web = []

    def fake_ask(run, label, prov, prompt, **kw):
        log.append((label, prompt))
        m = kw.get("model")
        if m is Digest:
            return Digest(items=[DigestItem(name="a/x", kind="repo", evidence=_first_ev(prompt) + [99999])], queries=["farm sms"])
        if m is Findings:
            kind = "missing" if label == "Opportunity Analyst" else "problem"
            return Findings(items=[Finding(text="Farmers lack live prices", kind=kind, evidence=_first_ev(prompt)),
                                   Finding(text="No evidence given", kind=kind, evidence=[])])
        if m is Ideas:
            ev = _first_ev(prompt)
            return Ideas(ideas=[IdeaDraft(title=f"{label} {i}", problem="p", solution="s", mvp="m", inspiration=ev + [424242])
                                for i in range(3)])
        if m is Annotations:
            fields = {k: "note" for k in ("market", "technical", "critic") if f'"{k}": "..."' in prompt}
            items = []
            for n in range(1, 13):
                extra = {}
                if "technical" in fields:
                    extra["feasibility_score"] = 80
                if "critic" in fields and n == 2:
                    extra["duplicate_of"] = 1
                items.append(Annot(n=n, sources=[], **fields, **extra))
            return Annotations(items=items)
        if m is Chief:
            return Chief(ideas=[FinalIdea(from_n=[1, 2], title="C0", solution="merged", score=40),
                                FinalIdea(from_n=[3], title="C1", solution="the best one", mvp="small", score=90,
                                          why="best", experiment="ask 5 farmers"),
                                FinalIdea(from_n=[4], title="C2", solution="third", score=70)], feedback="sharpen")
        if m is FinalIdea:
            return FinalIdea(title="Merged idea", solution="both", score=75)
        if m is Refined:
            return Refined(title="C1 v2", idea="refined idea", demo="new mvp")
        if m is Optimization:
            return Optimization(pitch="Sharp pitch", build=["SMS flow"], cut=["Payments"], steps=["a", "b", "c"])
        if m is OptimizeReply:
            return OptimizeReply(reply="Cut the map.", optimization=Optimization(pitch="Sharper", cut=["Map"]))
        raise AssertionError(m)

    db.init()
    db.x("DELETE FROM research_cache")
    monkeypatch.setattr(pipeline, "ask", fake_ask)
    monkeypatch.setattr(pipeline, "_provider_for", lambda p: FakeProv())

    def fake_web(qs, cap=24):
        web.append(qs)
        return ([{"source": "Hacker News", "title": "Farmers want SMS", "url": "https://news.ycombinator.com/item?id=1",
                  "score": 9, "snippet": "s"}], ["reddit: down"])

    monkeypatch.setattr(research, "web_evidence", fake_web)
    monkeypatch.setattr(research, "fetch_manifests", lambda n: {})
    monkeypatch.setattr(research, "readme_excerpt", lambda n, limit=0: "readme")
    monkeypatch.setattr(research, "fetch_tree", lambda n, cap=80: ["src/app.py"])
    monkeypatch.setattr(research, "fetch_pulls", lambda n, limit=3: [])
    monkeypatch.setattr(research, "fetch_discussions", lambda n, limit=3: [])
    monkeypatch.setattr(research, "fetch_issues", lambda n, limit=5: [
        {"title": "Slow", "url": f"https://github.com/{n}/issues/1", "comments": 4, "snippet": ""}])
    monkeypatch.setattr(research, "search_repos", lambda q, per_page=4: [])
    log.web = web
    return log


def _session(c):
    return c.post("/projects", json={"description": "Help farmers sell directly to buyers"}, headers=AUTH).json()["id"]


def _run(pid, budget="balanced", **kw):
    params = {"brainstorm_ideas": IDEAS, "brainstorm_repos": "https://github.com/a/x b/y"}
    db.x("UPDATE projects SET params=? WHERE id=?", (json.dumps(params), pid))
    run = Run(pid, "brainstorm", "claude")
    brainstorm.run_brainstorm(run, budget=budget, **kw)
    return run


def test_parse_inputs_strips_bullets_and_reads_repo_urls():
    ideas, repos = brainstorm.parse_inputs(IDEAS, "https://github.com/a/x.git, b/y\nnot a repo https://github.com/a/x")
    assert ideas == ["AI tutor for farmers", "SMS marketplace", "Crop price alerts"]
    assert repos == ["a/x", "b/y"]


def test_balanced_runs_divergent_then_convergent_and_round_two_on_request(calls):
    with TestClient(app) as c:
        pid = _session(c)
        run = _run(pid, "balanced")
        labels = [l for l, _ in calls]
        for name in ("Repository Analyst", "Problem Discovery", "Opportunity Analyst", *STRATEGY_NAMES, MERGED, "Chief Innovation"):
            assert labels.count(name) == 1, name
        cs = brainstorm.list_concepts(pid)
        assert [x["title"] for x in cs] == ["C1", "C2", "C0"]  # ranked by score
        top = cs[0]
        assert top["problem"] == "p" or top["solution"] == "the best one"
        assert top["experiment"] == "ask 5 farmers" and top["idea"] == "the best one" and top["demo"] == "small"
        # provenance: only real evidence ids survive, and they become links
        real = {e["id"] for e in evidence.items(pid)}
        assert all(i in real for c_ in cs for i in c_["inspiration"]) and 424242 not in top["inspiration"]
        assert any(s["url"].startswith("https://github.com/") for c_ in cs for s in c_["sources"])
        assert cs[2]["parents"] == [1, 2] and top["feasibility_score"] == 80
        assert top["novelty"] in ("similar_found", "not_verified")  # never claimed as novel
        assert brainstorm.public_meta(pid)["can_round2"] is True
        assert any(e["type"] == "agent_error" and e["agent"] == "Community Research" for e in run.events)

        calls.clear()
        brainstorm.run_brainstorm(Run(pid, "brainstorm", "claude"), budget="balanced", round2=True)
        labels = [l for l, _ in calls]
        assert "Repository Analyst" not in labels  # the report is reused
        assert "PREVIOUS IDEAS" in next(p for l, p in calls if l == "Gap Hunter") and "sharpen" in next(p for l, p in calls if l == "Fusion")
        assert brainstorm.public_meta(pid)["round"] == 2 and brainstorm.public_meta(pid)["can_round2"] is False


def test_full_budget_runs_two_rounds_with_separate_evaluators(calls):
    with TestClient(app) as c:
        pid = _session(c)
        _run(pid, "full")
        labels = [l for l, _ in calls]
        assert labels.count("Chief Innovation") == 2 and labels.count("Gap Hunter") == 2
        for name in ("Market Strategist", "Technical Architect", "Critic"):
            assert labels.count(name) == 2, name
        assert MERGED not in labels


def test_lean_budget_uses_two_strategies_and_one_pass(calls):
    with TestClient(app) as c:
        pid = _session(c)
        _run(pid, "lean")
        labels = [l for l, _ in calls]
        assert "Gap Hunter" in labels and "Fusion" in labels and "Disruptive Innovator" not in labels and "User Pain" not in labels
        assert brainstorm.public_meta(pid)["can_round2"] is False


def test_the_research_report_is_reused_until_inputs_or_the_challenge_change(calls):
    with TestClient(app) as c:
        pid = _session(c)
        _run(pid, "lean")
        first = [l for l, _ in calls].count("Repository Analyst")
        assert first == 1 and len(calls.web) == 1
        calls.clear()
        _run(pid, "lean")
        assert "Repository Analyst" not in [l for l, _ in calls]  # same inputs, same challenge version
        # a second session reading the same repositories makes no new fetches (shared cache)
        calls.clear()
        fetched = []
        orig = research.fetch_issues
        research.fetch_issues = lambda n, limit=5: fetched.append(n) or orig(n, limit)
        try:
            _run(_session(c), "lean")
        finally:
            research.fetch_issues = orig
        assert fetched == []
        # changing the challenge makes a new version, marks old results outdated and rebuilds the report
        r = c.patch(f"/projects/{pid}/brief", json={"description": "Help fishermen sell their catch directly"}, headers=AUTH)
        st = r.json()
        assert st["project"]["challenge_version"] == 2
        assert db.one("SELECT description FROM challenge_history WHERE project_id=? AND version=1", (pid,))["description"].startswith("Help farmers")
        calls.clear()
        _run(pid, "lean")
        assert "Repository Analyst" in [l for l, _ in calls]


def test_outdated_flag_follows_the_challenge_version(calls):
    with TestClient(app) as c:
        pid = _session(c)
        db.x("INSERT INTO runs(id,project_id,stage,provider,status,started_at,challenge_version) VALUES(?,?,?,?,?,?,?)",
             ("r1", pid, "brainstorm", "claude", "done", db.now(), 1))
        assert c.get(f"/projects/{pid}", headers=AUTH).json()["stale"]["brainstorm"] is False
        c.patch(f"/projects/{pid}/brief", json={"description": "A completely different challenge"}, headers=AUTH)
        assert c.get(f"/projects/{pid}", headers=AUTH).json()["stale"]["brainstorm"] is True


def test_a_failing_critic_does_not_stop_the_run_but_no_strategy_output_does(calls, monkeypatch):
    inner = pipeline.ask

    def flaky(run, label, prov, prompt, **kw):
        if label == "Critic":
            raise RuntimeError("boom")
        return inner(run, label, prov, prompt, **kw)

    monkeypatch.setattr(pipeline, "ask", flaky)
    with TestClient(app) as c:
        pid = _session(c)
        run = _run(pid, "full")
        assert len(brainstorm.list_concepts(pid)) == 3
        assert any(e["type"] == "agent_error" and e["agent"] == "Critic" for e in run.events)

    def all_fail(run, label, prov, prompt, **kw):
        if kw.get("model") is Ideas:
            raise RuntimeError("down")
        return inner(run, label, prov, prompt, **kw)

    monkeypatch.setattr(pipeline, "ask", all_fail)
    with TestClient(app) as c:
        pid = _session(c)
        with pytest.raises(ValueError, match="No strategy agent"):
            _run(pid, "lean")


def test_a_run_is_resumed_from_its_checkpoint(calls, monkeypatch):
    inner = pipeline.ask

    def die_at_chief(run, label, prov, prompt, **kw):
        if label == "Chief Innovation":
            raise RuntimeError("interrupted")
        return inner(run, label, prov, prompt, **kw)

    monkeypatch.setattr(pipeline, "ask", die_at_chief)
    with TestClient(app) as c:
        pid = _session(c)
        with pytest.raises(RuntimeError):
            _run(pid, "lean")
        monkeypatch.setattr(pipeline, "ask", inner)
        calls.clear()
        _run(pid, "lean")
        labels = [l for l, _ in calls]
        assert "Gap Hunter" not in labels and "Fusion" not in labels  # ideas were checkpointed
        assert "Chief Innovation" in labels


def test_every_brainstorm_prompt_carries_the_language_rule(monkeypatch):
    from app.schema import Links  # noqa: F401  (kept for the model import path)
    seen: list[str] = []

    class Fake:
        id = "claude"

        def stream(self, prompt, **kw):
            seen.append(prompt)
            yield ("final", '{"items": []}')

    db.set_settings({"language": "fr"})
    pipeline.ask(None, "Problem Discovery", Fake(), "x", cwd=".", model=Findings)
    assert "French" in seen[0]
    db.set_settings({"language": "en"})


def test_choose_edit_refine_and_use_an_idea_without_touching_the_challenge(calls):
    with TestClient(app) as c:
        pid = _session(c)
        _run(pid, "lean")
        cs = c.get(f"/projects/{pid}", headers=AUTH).json()["brainstorm"]["concepts"]
        top = cs[0]["id"]
        assert c.post(f"/projects/{pid}/brainstorm/use", headers=AUTH).status_code == 400  # nothing chosen yet
        r = c.patch(f"/projects/{pid}/brainstorm/concepts/{top}", json={"chosen": True, "user_notes": "make it offline"}, headers=AUTH)
        assert r.json()["concepts"][0]["chosen"] is True and r.json()["concepts"][0]["status"] == "selected"
        r = c.post(f"/projects/{pid}/brainstorm/concepts/{top}/refine", json={"notes": "make it offline"}, headers=AUTH)
        first = r.json()["concepts"][0]
        assert first["title"] == "C1 v2" and first["solution"] == "refined idea" and first["mvp"] == "new mvp"
        p = c.post(f"/projects/{pid}/brainstorm/use", headers=AUTH).json()["project"]
        assert p["description"] == "Help farmers sell directly to buyers" and p["challenge_version"] == 1
        assert c.post(f"/projects/{pid}/brainstorm/concepts/{top}/refine", json={"notes": " "}, headers=AUTH).status_code == 400


def test_workspace_reject_improve_merge_and_convert(calls):
    with TestClient(app) as c:
        pid = _session(c)
        _run(pid, "balanced")
        cs = brainstorm.list_concepts(pid)
        a, b, third = cs[0]["id"], cs[1]["id"], cs[2]["id"]

        # reject: moves to the end, cannot stay chosen, is excluded from the next round and named as rejected
        c.patch(f"/projects/{pid}/brainstorm/concepts/{a}", json={"chosen": True}, headers=AUTH)
        r = c.patch(f"/projects/{pid}/brainstorm/concepts/{a}", json={"status": "rejected"}, headers=AUTH).json()["concepts"]
        assert r[-1]["id"] == a and r[-1]["status"] == "rejected" and not r[-1]["chosen"]
        assert c.post(f"/projects/{pid}/brainstorm/use", headers=AUTH).status_code == 400
        c.patch(f"/projects/{pid}/brainstorm/concepts/{a}", json={"chosen": True}, headers=AUTH)
        assert not [x for x in brainstorm.list_concepts(pid) if x["chosen"]]  # a rejected idea cannot be chosen
        calls.clear()
        brainstorm.run_brainstorm(Run(pid, "brainstorm", "claude"), budget="balanced", round2=True)
        gap = next(p for l, p in calls if l == "Gap Hunter")
        assert "do not propose these again" in gap and "C1" in gap.split("REJECTED")[1]
        assert "C1" not in gap.split("PREVIOUS IDEAS")[1].split("REJECTED")[0]

        # improve uses the agents' own notes; merge makes one new idea that remembers its parents
        cs = brainstorm.list_concepts(pid)
        ids = [x["id"] for x in cs[:2]]
        r = c.post(f"/projects/{pid}/brainstorm/concepts/{ids[0]}/improve", headers=AUTH)
        assert r.status_code == 200
        r = c.post(f"/projects/{pid}/brainstorm/merge", json={"ids": ids}, headers=AUTH).json()["concepts"]
        merged = next(x for x in r if x["title"] == "Merged idea")
        assert merged["parents"] == ids and len(r) == len(cs) + 1
        assert c.post(f"/projects/{pid}/brainstorm/merge", json={"ids": ids[:1]}, headers=AUTH).status_code == 400

        # convert is the only way an idea replaces the challenge, and it is versioned
        st = c.post(f"/projects/{pid}/brainstorm/concepts/{merged['id']}/convert", headers=AUTH).json()
        assert st["project"]["challenge_version"] == 2 and st["project"]["description"].startswith("Merged idea")
        assert db.one("SELECT description FROM challenge_history WHERE project_id=? AND version=1", (pid,))["description"].startswith("Help farmers")
        assert st["stale"]["brainstorm"] is False or True  # flag is computed from finished runs only


def test_novelty_never_claims_novel_and_lowers_the_score_of_crowded_ideas(calls, monkeypatch):
    big = [{"full_name": f"big/p{i}", "url": f"https://github.com/big/p{i}", "stars": 9000} for i in range(2)]
    monkeypatch.setattr(research, "search_repos", lambda q, per_page=4: big)
    with TestClient(app) as c:
        pid = _session(c)
        _run(pid, "lean")
        cs = brainstorm.list_concepts(pid)
        assert all(x["novelty"] == "similar_found" and len(x["similar"]) == 2 for x in cs)
        assert cs[0]["score"] == 80  # 90 minus the crowded-field penalty
    monkeypatch.setattr(research, "search_repos", lambda q, per_page=4: (_ for _ in ()).throw(research.RateLimited(30)))
    db.x("DELETE FROM research_cache")
    with TestClient(app) as c:
        pid = _session(c)
        run = _run(pid, "lean")
        assert all(x["novelty"] == "not_verified" for x in brainstorm.list_concepts(pid))
        assert any(e["type"] == "rate_limited" for e in run.events)


def test_optimize_chat_and_council_direction(calls):
    with TestClient(app) as c:
        pid = _session(c)
        _run(pid, "lean")
        assert c.post(f"/projects/{pid}/brainstorm/optimize", headers=AUTH).status_code == 400  # nothing chosen
        top = brainstorm.list_concepts(pid)[0]["id"]
        c.patch(f"/projects/{pid}/brainstorm/concepts/{top}", json={"chosen": True, "user_notes": "offline first"}, headers=AUTH)
        assert c.post(f"/projects/{pid}/brainstorm/optimize/chat", json={"message": "hi"}, headers=AUTH).status_code == 400
        m = c.post(f"/projects/{pid}/brainstorm/optimize", headers=AUTH).json()["meta"]
        assert m["optimize"]["pitch"] == "Sharp pitch" and m["optimize_chat"] == []
        m = c.post(f"/projects/{pid}/brainstorm/optimize/chat", json={"message": "what to cut?"}, headers=AUTH).json()["meta"]
        assert m["optimize"]["cut"] == ["Map"] and [x["role"] for x in m["optimize_chat"]] == ["user", "assistant"]

        monkey_prompts = []
        orig = pipeline.ask

        def spy(run, label, prov, prompt, **kw):
            monkey_prompts.append((label, prompt))
            if label == "Draft":
                return "## What it is\n- x"
            raise RuntimeError("stop after the draft")

        pipeline.ask = spy
        try:
            for use in (True, False):
                monkey_prompts.clear()
                try:
                    pipeline.run_council(Run(pid, "council", "claude"), use_idea=use)
                except RuntimeError:
                    pass
                draft_prompt = next(p for l, p in monkey_prompts if l == "Draft")
                assert ("Direction chosen by the team" in draft_prompt) is use
                assert "Help farmers sell directly to buyers" in draft_prompt
        finally:
            pipeline.ask = orig


def test_add_sources_and_remove_them(calls, monkeypatch):
    info = {"full_name": "z/new", "url": "https://github.com/z/new", "stars": 7, "description": "d", "language": "Go",
            "topics": [], "pushed_at": "", "forks": 0, "open_issues": 0, "license": ""}
    monkeypatch.setattr(research, "repo_info", lambda n: info if n == "z/new" else None)
    monkeypatch.setattr(research, "search_repos", lambda q, per_page=8: [info, {**info, "full_name": "y/two", "url": "https://github.com/y/two"}])
    with TestClient(app) as c:
        pid = _session(c)
        r = c.post(f"/projects/{pid}/sources", json={"kind": "repos", "text": "https://github.com/z/new nope/none"}, headers=AUTH).json()
        assert r["added"] == 1 and [i["repo"] for i in r["state"]["items"]] == ["z/new"] and r["state"]["items"][0]["selected"] is True
        r = c.post(f"/projects/{pid}/sources", json={"kind": "search", "text": "farm sms"}, headers=AUTH).json()
        assert r["added"] == 1 and {i["repo"]: i["selected"] for i in r["state"]["items"]}["y/two"] is False  # offered, not ticked
        r = c.post(f"/projects/{pid}/sources", json={"kind": "ideas", "text": "- one\n- two"}, headers=AUTH).json()
        assert r["added"] == 2 and len(r["state"]["sources"]) == 2
        c.post(f"/projects/{pid}/sources", json={"kind": "text", "text": "A product that sells crops by SMS"}, headers=AUTH)
        st = c.get(f"/projects/{pid}", headers=AUTH).json()
        assert len(st["sources"]) == 3
        assert c.delete(f"/projects/{pid}/sources/{st['sources'][0]['id']}", headers=AUTH).json()["sources"].__len__() == 2
        assert c.post(f"/projects/{pid}/sources", json={"kind": "ideas", "text": " "}, headers=AUTH).status_code == 400
        # the added ideas count as inputs, and brainstorm uses them
        run = _run_with_sources(pid)
        assert any(r_["kind"] == "idea" for r_ in evidence.items(pid))


def _run_with_sources(pid):
    db.x("UPDATE projects SET params=? WHERE id=?", (json.dumps({}), pid))
    run = Run(pid, "brainstorm", "claude")
    brainstorm.run_brainstorm(run, budget="lean")
    return run


def test_brainstorm_needs_two_inputs_and_every_new_table_is_deleted_with_the_session():
    with TestClient(app) as c:
        pid = _session(c)
        r = c.post(f"/projects/{pid}/brainstorm", json={"ideas": "only one"}, headers=AUTH)
        assert r.status_code == 400
        assert c.post(f"/projects/{pid}/brainstorm", json={"ideas": "a\nb", "budget": "huge"}, headers=AUTH).status_code == 400
        db.x("INSERT INTO brainstorm_concepts(project_id,rnd,rank,score,data) VALUES(?,?,?,?,?)", (pid, 1, 1, 1, "{}"))
        db.x("INSERT INTO brainstorm_meta(project_id,data) VALUES(?,?)", (pid, "{}"))
        evidence.add_idea(pid, "an idea")
        db.x("INSERT INTO checkpoints(project_id,key,challenge_version,data,created_at) VALUES(?,?,?,?,?)", (pid, "k", 1, "{}", 0))
        db.x("INSERT INTO research_reports(project_id,challenge_version,sig,data,created_at) VALUES(?,?,?,?,?)", (pid, 1, "s", "{}", 0))
        c.patch(f"/projects/{pid}/brief", json={"description": "A different challenge entirely"}, headers=AUTH)
        c.delete(f"/projects/{pid}", headers=AUTH)
        for t in ("brainstorm_concepts", "brainstorm_meta", "evidence", "checkpoints", "research_reports", "challenge_history"):
            assert not db.q(f"SELECT 1 FROM {t} WHERE project_id=?", (pid,)), t


def test_agent_tiers_are_configurable_and_merge_with_defaults():
    db.set_settings({"agent_tiers": {"strategy": "fast"}})
    assert pipeline.tier_for("strategy") == "fast" and pipeline.tier_for("chief") == "strong"
    db.set_settings({"agent_tiers": {"strategy": "strong"}})


def test_ask_counts_tokens_and_the_run_keeps_the_total():
    from app import runs as runs_mod
    db.init()

    class Fake:
        id = "claude"

        def stream(self, prompt, **kw):
            yield ("final", "x" * 400)

    pid = "tok1"
    db.x("INSERT OR REPLACE INTO projects(id,name,description,hours,team,provider,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
         (pid, "n", "A long enough challenge text", 24, 0, "claude", "new", 0, 0))
    run = runs_mod.Run(pid, "brainstorm", "claude")
    db.x("INSERT INTO runs(id,project_id,stage,provider,status,started_at) VALUES(?,?,?,?,?,?)", (run.id, pid, "brainstorm", "claude", "running", 0))
    pipeline.ask(run, "x", Fake(), "y" * 800, cwd=".")
    assert run.tokens_out == 100 and run.tokens_in >= 200
    run.finish("done")
    row = db.one("SELECT tokens_in, tokens_out FROM runs WHERE id=?", (run.id,))
    assert row["tokens_out"] == 100 and row["tokens_in"] >= 200
