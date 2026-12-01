import os
import os as _os; _os.environ.setdefault("COUNCIL_NO_WARMUP", "1")
import sys
import tempfile
from pathlib import Path

os.environ["COUNCIL_DATA"] = tempfile.mkdtemp(prefix="200ok-test-")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import providers  # noqa: E402


def _opencode_with(output: str, monkeypatch):
    monkeypatch.setattr(providers, "run_text", lambda *a, **k: output)
    monkeypatch.setattr(providers.OpenCode, "exe", lambda self: "opencode")
    providers._cache.clear()
    return providers.OpenCode().auth_status()


CONSOLE = "\x1b[0m\r\n\x1b[90m┌\x1b[39m  Credentials\n\x1b[90m│\x1b[39m\n\x1b[34m●\x1b[39m  Google \x1b[90mapi\x1b[39m\n│\n\x1b[34m●\x1b[39m  DeepSeek \x1b[90mapi\x1b[39m\n│\n└  2 credentials\n"
NO_CONSOLE = "T  Credentials\n|\n•  Google api\n|\n•  GitHub Copilot oauth\n|\n—  2 credentials\n\nT  Environment\n|\n•  OpenAI OPENAI_API_KEY\n"


def test_opencode_auth_parses_console_output(monkeypatch):
    r = _opencode_with(CONSOLE, monkeypatch)
    assert r["logged_in"] and r["account"] == "Google, DeepSeek"


def test_opencode_auth_parses_plain_bullets_and_ignores_env_block(monkeypatch):
    r = _opencode_with(NO_CONSOLE, monkeypatch)
    assert r["logged_in"] and r["account"] == "Google, GitHub Copilot" and r["plan"] == "2 credentials"


def test_opencode_auth_no_credentials(monkeypatch):
    r = _opencode_with("T  Credentials\n|\n—  0 credentials\n", monkeypatch)
    assert not r["logged_in"]


def test_failed_checks_are_not_cached():
    providers._cache.clear()
    calls = []

    def flaky():
        calls.append(1)
        return {"logged_in": False, "error": "timeout"} if len(calls) == 1 else {"logged_in": True}

    assert providers._cached("k", 60, flaky)["logged_in"] is False
    assert providers._cached("k", 60, flaky)["logged_in"] is True


def test_opencode_models_parse_group_and_rank_logged_in(monkeypatch):
    out = "opencode/big-pickle\ngoogle/gemini-2.5-flash\nopenai/gpt-5\nnoise line\n\x1b[90mdeepseek/deepseek-v4\x1b[0m\n"
    monkeypatch.setattr(providers, "run_text", lambda *a, **k: out)
    monkeypatch.setattr(providers.OpenCode, "exe", lambda self: "opencode")
    monkeypatch.setattr(providers.OpenCode, "auth_status", lambda self: {"account": "Google, DeepSeek"})
    providers._cache.clear()
    res = providers.OpenCode().models()
    ids = [m["id"] for m in res["models"]]
    assert "noise line" not in ids and len(ids) == 4
    assert [m["group"] for m in res["models"][:2]] == ["deepseek (logged in)", "google (logged in)"]
    assert res["models"][-1]["group"] in ("openai", "opencode")


def test_builtin_model_lists_have_defaults():
    assert any(m["id"] == "haiku" for m in providers.Claude().models()["models"])


def test_analyse_batches_projects_and_reports_which_were_skipped(monkeypatch):
    from app import pipeline
    from app.schema import RepoSummary, Summaries
    from app.runs import Run

    seen_chunks = []

    def fake_ask(run, label, prov, prompt, **kw):
        names = [ln.split()[1] for ln in prompt.splitlines() if ln.startswith("REPO ")]
        seen_chunks.append(names)
        # the model "forgets" one project in every batch
        return Summaries(items=[RepoSummary(repo=n, stack="x", advantages=["a"]) for n in names[:-1]])

    monkeypatch.setattr(pipeline, "ask", fake_ask)
    repos = [{"full_name": f"o/r{i}", "stars": i, "forks": 0, "language": "", "pushed_at": "", "topics": [],
              "description": "", "manifests": {}, "readme": ""} for i in range(6)]
    project = {"description": "idea", "params": "{}"}
    out = pipeline._analyse(Run("p", "research", "claude"), None, project, repos)
    assert [len(c) for c in seen_chunks] == [4, 2]           # batches of four
    assert sorted(out) == ["o/r0", "o/r1", "o/r2", "o/r4"]   # r3 and r5 were skipped, so they get a retry
    missed = [r for r in repos if r["full_name"].lower() not in out]
    assert [m["full_name"] for m in missed] == ["o/r3", "o/r5"]


def _capture_prompts(monkeypatch):
    """Replace the provider with one that records the prompt and returns valid JSON."""
    from app import pipeline
    seen = []

    class Fake:
        id = "claude"

        def stream(self, prompt, **kw):
            seen.append(prompt)
            yield ("final", '{"queries": ["a"]}')

    return pipeline, Fake(), seen


def test_language_setting_is_validated():
    from app import db
    db.init()
    assert db.set_settings({"language": "fr"})["language"] == "fr"
    assert db.set_settings({"language": "klingon"})["language"] == "fr"  # rejected, unchanged
    assert db.set_settings({"language": "ar"})["language"] == "ar"
    db.set_settings({"language": "en"})


def test_every_ai_prompt_asks_for_the_chosen_language(monkeypatch):
    from app import db
    from app.schema import Queries
    pipeline, fake, seen = _capture_prompts(monkeypatch)
    for code, name in (("fr", "French"), ("ar", "Arabic"), ("en", "English")):
        db.set_settings({"language": code})
        seen.clear()
        pipeline.ask(None, "x", fake, "Do the thing.", cwd=".", model=Queries)
        assert f"Write every human-readable text value in {name}" in seen[0]
        assert "Keep JSON keys" in seen[0]
    db.set_settings({"language": "ar"})
    seen.clear()
    pipeline.ask(None, "x", fake, "Do the thing.", cwd=".", model=Queries)
    assert "Modern Standard Arabic" in seen[0]
    db.set_settings({"language": "en"})


def test_search_queries_are_not_localised(monkeypatch):
    from app import db
    from app.schema import Queries
    pipeline, fake, seen = _capture_prompts(monkeypatch)
    db.set_settings({"language": "fr"})
    pipeline.ask(None, "q", fake, "Suggest queries.", cwd=".", model=Queries, localise=False)
    assert "LANGUAGE:" not in seen[0]
    db.set_settings({"language": "en"})


def test_retry_prompt_keeps_the_language_rule(monkeypatch):
    from app import db
    from app.schema import Queries
    from app import pipeline
    db.set_settings({"language": "ar"})
    seen = []

    class Flaky:
        id = "claude"

        def stream(self, prompt, **kw):
            seen.append(prompt)
            yield ("final", "not json" if len(seen) == 1 else '{"queries": ["a"]}')

    out = pipeline.ask(None, "x", Flaky(), "Do it.", cwd=".", model=Queries)
    assert out.queries == ["a"] and len(seen) == 2 and "Arabic" in seen[1]
    db.set_settings({"language": "en"})


# ------------------------------------------------------------- provider checks
def test_opencode_reports_errors_from_its_json_stream(monkeypatch):
    import json
    import pytest
    from app.runner import ProcError

    err = {"type": "error", "error": {"name": "APIError", "data": {"message": "This model is no longer available to new users."}}}
    monkeypatch.setattr(providers, "run_stream", lambda *a, **k: iter([json.dumps(err)]))
    monkeypatch.setattr(providers.OpenCode, "exe", lambda self: "opencode")
    with pytest.raises(ProcError) as e:
        list(providers.OpenCode().stream("hi", cwd="."))
    assert "no longer available" in str(e.value)


def test_verify_records_whether_the_provider_can_really_answer(monkeypatch):
    from app.runner import ProcError

    class Good(providers.Provider):
        id = "good"
        def stream(self, prompt, **kw):
            yield ("final", "ok")

    class Bad(providers.Provider):
        id = "bad"
        def stream(self, prompt, **kw):
            raise ProcError("exited with code 1", 1, "Error authenticating: IneligibleTierError: no longer supported\n  at x")
            yield  # pragma: no cover

    assert Good().verify()["ok"] is True
    res = Bad().verify()
    assert res["ok"] is False and "IneligibleTierError" in res["error"]
    assert providers._verified["bad"]["checked_at"] > 0


# ------------------------------------------------------------------ Antigravity adapter
def _agy_events(*events):
    import json
    return lambda *a, **k: iter(json.dumps(e) for e in events)


def _fake_agy(monkeypatch, *events):
    monkeypatch.setattr(providers, "run_stream", _agy_events(*events))
    monkeypatch.setattr(providers.Antigravity, "exe", lambda self: "agy")


def test_antigravity_streams_text_and_tool_use(monkeypatch):
    _fake_agy(
        monkeypatch,
        {"event": "init", "init": {"model": "m"}},
        {"event": "step_update", "step_update": {"step_type": "agent_response", "state": "ACTIVE", "text_delta": "Hel"}},
        {"event": "step_update", "step_update": {"step_type": "tool", "state": "ACTIVE", "tool_name": "write_file",
                                                  "tool_info": {"parameters": {"Path": "C:/x/a.txt"}}}},
        {"event": "step_update", "step_update": {"step_type": "tool", "state": "DONE", "tool_name": "write_file"}},
        {"event": "result", "result": {"status": "SUCCESS", "response": "Hello\n"}},
    )
    out = list(providers.Antigravity().stream("hi", cwd="."))
    assert ("delta", "Hel") in out and ("log", "write_file C:/x/a.txt") in out
    assert out[-1] == ("final", "Hello")
    assert sum(1 for k, *_ in out if k == "log") == 1  # only the start of a tool call is reported


def test_antigravity_failed_result_and_missing_result_raise(monkeypatch):
    import pytest
    from app.runner import ProcError
    _fake_agy(monkeypatch, {"event": "result", "result": {"status": "ERROR", "error": "model quota exceeded"}})
    with pytest.raises(ProcError) as e:
        list(providers.Antigravity().stream("hi", cwd="."))
    assert "quota" in str(e.value)
    monkeypatch.setattr(providers, "run_stream", lambda *a, **k: iter(["jetski: no output produced - a tool needed permission"]))
    with pytest.raises(ProcError) as e2:
        list(providers.Antigravity().stream("hi", cwd="."))
    assert "no output produced" in str(e2.value)


def test_antigravity_command_line_and_modes(monkeypatch):
    from app import db
    seen = {}

    def fake_run_stream(argv, **kw):
        seen["argv"], seen["env"] = argv, kw.get("env")
        return iter(['{"event": "result", "result": {"status": "SUCCESS", "response": "ok"}}'])

    monkeypatch.setattr(providers, "run_stream", fake_run_stream)
    monkeypatch.setattr(providers.Antigravity, "exe", lambda self: "agy")
    prompt = '-starts with a dash "quoted" & %PATH%\nمرحبا'
    list(providers.Antigravity().stream(prompt, cwd=".", mode="text", tier="fast"))
    argv = seen["argv"]
    assert f"--print={prompt}" in argv                      # one argument, so a leading dash cannot become a flag
    assert argv[argv.index("--mode") + 1] == "plan"         # text steps cannot change anything
    assert argv[argv.index("--model") + 1] == db.get_settings()["antigravity_model_fast"]
    assert seen["env"]["USERPROFILE"].endswith(tuple("0123456789abcdefghijklmnopqrstuvwxyz_")) and "home-" in seen["env"]["USERPROFILE"]
    list(providers.Antigravity().stream("x", cwd=".", mode="build", tier="strong", model="claude-sonnet-4-6"))
    argv = seen["argv"]
    assert argv[argv.index("--mode") + 1] == "accept-edits" and argv[argv.index("--model") + 1] == "claude-sonnet-4-6"


def test_antigravity_private_home_is_removed_and_has_no_mcp_servers():
    import json
    from pathlib import Path
    with providers.agy_home() as env:
        home = Path(env["USERPROFILE"])
        assert json.loads((home / ".gemini" / "config" / "mcp_config.json").read_text()) == {"mcpServers": {}}
        assert env["HOME"] == env["USERPROFILE"]
    assert not home.exists()


def test_long_prompts_are_shortened_in_the_middle_keeping_task_and_rules():
    long = "TASK: do it\n" + ("filler " * 9000) + "\nRULES: reply in JSON"
    fitted = providers._fit_prompt(long)
    assert len(fitted) < providers.AGY_MAX_PROMPT and fitted.startswith("TASK: do it") and fitted.endswith("RULES: reply in JSON")
    assert providers._fit_prompt("short") == "short"


def test_antigravity_models_are_grouped(monkeypatch):
    out = "Fetching available models...\ngemini-3.8-flash-low\tGemini 3.8 Flash (Low)\nclaude-sonnet-4-6\tClaude Sonnet 4.6 (Thinking)\ngpt-oss-120b-medium\tGPT-OSS 120B (Medium)\n"
    monkeypatch.setattr(providers, "run_text", lambda *a, **k: out)
    monkeypatch.setattr(providers.Antigravity, "exe", lambda self: "agy")
    providers._cache.clear()
    res = providers.Antigravity().models()
    assert {m["id"]: m["group"] for m in res["models"]} == {
        "gemini-3.8-flash-low": "Gemini", "claude-sonnet-4-6": "Claude", "gpt-oss-120b-medium": "Other models"}


def test_antigravity_login_state_follows_the_last_test_call():
    providers._verified.pop("antigravity", None)
    a = providers.Antigravity()
    assert a.auth_status()["logged_in"] is True                       # optimistic until tested
    providers._verified["antigravity"] = {"ok": False, "error": "You are not logged into Antigravity.", "checked_at": 1}
    assert a.auth_status()["logged_in"] is False
    providers._verified["antigravity"] = {"ok": False, "error": "model quota exceeded", "checked_at": 1}
    assert a.auth_status()["logged_in"] is True                       # signed in, just failing for another reason
    providers._verified.pop("antigravity", None)


def test_tiered_models_for_antigravity_sessions():
    from app import pipeline
    p = {"model_fast": "gemini-3.8-flash-low", "model_strong": "gemini-4-hydrogen-medium"}
    a = providers.get("antigravity")
    assert pipeline._model_for(p, a, "fast") == "gemini-3.8-flash-low"
    assert pipeline._model_for(p, a, "strong") == "gemini-4-hydrogen-medium"


def test_gemini_cli_provider_is_gone():
    assert [k for k, v in providers.PROVIDERS.items() if v.kind == "cli"] == ["claude", "antigravity", "opencode"]
    assert "gemini" not in providers.PROVIDERS
    import pytest
    with pytest.raises(KeyError):
        providers.get("gemini")


def test_sessions_that_used_the_gemini_cli_move_to_antigravity():
    from app import db
    db.init()
    db.x("INSERT INTO projects(id,name,description,hours,team,provider,status,model_fast,model_strong,created_at,updated_at)"
         " VALUES('old1','Old','desc',24,0,'gemini','new','gemini-2.5-pro','gemini-2.5-pro',1,1)")
    db.x("INSERT OR REPLACE INTO settings(key,value) VALUES('default_provider','\"gemini\"')")
    db.x("INSERT OR REPLACE INTO settings(key,value) VALUES('gemini_model','\"gemini-2.5-pro\"')")
    db.init()  # the migration runs on every start
    row = db.one("SELECT provider, model_fast, model_strong FROM projects WHERE id='old1'")
    assert row == {"provider": "antigravity", "model_fast": None, "model_strong": None}
    s = db.get_settings()
    assert s["default_provider"] == "claude" and "gemini_model" not in s


def _verbose(*entries):
    import json
    out = ""
    for mid, cost, extra in entries:
        d = {"id": mid.split("/", 1)[1], "providerID": mid.split("/", 1)[0], "cost": {"input": cost, "output": cost},
             "capabilities": {"output": {"text": True}}, "status": "active", **extra}
        out += f"{mid}\n{json.dumps(d, indent=2)}\n"
    return out


def test_opencode_lists_free_models_first_and_ready_ones_before_those_needing_a_key(monkeypatch):
    out = _verbose(
        ("opencode/big-pickle", 0, {}),                                   # OpenCode's own free model: no sign-in needed
        ("opencode/claude-opus", 15, {}),
        ("google/gemma-4", 0, {}),                                         # free, and the user is signed in to Google
        ("deepseek/deepseek-v4", 1, {}),
        ("openrouter/vendor/model:free", 0, {}),                           # free, but no OpenRouter credential here
        ("google/lyria-3", 0, {"capabilities": {"output": {"text": False}}}),   # free but not a chat model
        ("opencode/old-free", 0, {"status": "deprecated"}),                # free but retired
        ("google/lyria-3-pro", 0, {}),                                     # a music model that claims text output
        ("openrouter/openrouter/auto", 0, {}),                             # a router: zero listed cost, paid in practice
        ("openrouter/openrouter/free", 0, {}),                             # the real free router
    )
    monkeypatch.setattr(providers, "run_text", lambda *a, **k: out)
    monkeypatch.setattr(providers.OpenCode, "exe", lambda self: "opencode")
    monkeypatch.setattr(providers.OpenCode, "auth_status", lambda self: {"account": "Google, DeepSeek"})
    providers._cache.clear()
    res = providers.OpenCode().models()["models"]
    groups = [m["group"] for m in res]
    assert groups[:2] == ["Free models", "Free models"] and groups[2] == "Free models (need a key)"
    assert {m["id"] for m in res if m["group"] == "Free models"} == {"opencode/big-pickle", "google/gemma-4"}
    assert sorted(m["id"] for m in res if m["group"] == "Free models (need a key)") == ["openrouter/openrouter/free", "openrouter/vendor/model:free"]
    free_ids = {m["id"] for m in res if m["free"]}
    assert not free_ids & {"google/lyria-3", "google/lyria-3-pro", "opencode/old-free", "opencode/claude-opus", "openrouter/openrouter/auto"}
    paid = {m["id"]: m["group"] for m in res if not m["free"]}
    assert paid["deepseek/deepseek-v4"] == "deepseek (logged in)" and paid["opencode/claude-opus"] == "opencode"
    assert next(m for m in res if m["id"] == "google/gemma-4")["label"] == "google/gemma-4"   # the free group shows the full id
