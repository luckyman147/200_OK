"""API providers (Ollama, OpenRouter, DeepSeek, Grok and friends) against a mock OpenAI-compatible server."""
import json
import os
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

os.environ["COUNCIL_DATA"] = tempfile.mkdtemp(prefix="200ok-api-test-")
os.environ["COUNCIL_TOKEN"] = "t0k"
os.environ["COUNCIL_NO_WARMUP"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import apiproviders, db, providers  # noqa: E402
from app.apiproviders import FileBlocks, safe_rel_path  # noqa: E402
from app.main import app  # noqa: E402
from app.runner import Cancelled, ProviderError  # noqa: E402

AUTH = {"Authorization": "Bearer t0k"}
REQUESTS: list[dict] = []


class Mock(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):  # keep the test output quiet
        pass

    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/v1/models":
            self._json(200, {"data": [{"id": "mock-chat-mini"}, {"id": "mock-pro-large"}, {"id": "text-embedding-x"},
                                     {"id": "vendor/alpha-flash"}, {"id": "vendor/beta-pro"}]})
        elif self.path == "/v1/auth/key":
            self._json(200, {"data": {"usage": 1.25, "limit": 10, "label": "k"}})
        elif self.path == "/user/balance":
            self._json(200, {"is_available": True, "balance_infos": [{"currency": "USD", "total_balance": "7.50"}]})
        else:
            self._json(404, {"error": {"message": "nope"}})

    def _sse(self, chunks, usage=None, delay=0.0):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        def emit(obj):
            data = f"data: {json.dumps(obj)}\n\n".encode()
            self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
            self.wfile.flush()

        try:
            for c in chunks:
                emit({"choices": [{"delta": {"content": c}}]})
                if delay:
                    time.sleep(delay)
            if usage:
                emit({"choices": [], "usage": usage})
            done = b"data: [DONE]\n\n"
            self.wfile.write(f"{len(done):x}\r\n".encode() + done + b"\r\n0\r\n\r\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(n) or b"{}")
        REQUESTS.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": body})
        model = body.get("model", "")
        user = body["messages"][-1]["content"]
        if model == "bad-key":
            return self._json(401, {"error": {"message": "Incorrect API key provided"}})
        if model == "limit-model" and ("stream_options" in body or body.get("max_tokens", 0) > 4096):
            return self._json(400, {"error": {"message": "max_tokens is too large; stream_options not supported"}})
        usage = {"prompt_tokens": 11, "completion_tokens": 5} if "stream_options" in body else None
        if model == "slow-model":
            return self._sse([f"word{i} " for i in range(200)], delay=0.05)
        if "===FILE:" in user:  # a build request
            if model == "cut-off":
                return self._sse(["Here you go\n===FILE: a.txt===\nhello\n===END FILE===\n===FILE: b.txt===\npart"], usage)
            if model == "no-files":
                return self._sse(["Sorry, I cannot do that."], usage)
            text = ("Building now.\n===FILE: README.md===\n# Demo\n===END FILE===\n"
                    "===FILE: src/app.js===\n```js\nconsole.log(1)\n```\n===END FILE===\n"
                    "===FILE: ../evil.txt===\nowned\n===END FILE===\n"
                    "===FILE: C:/Windows/evil.txt===\nowned\n===END FILE===\n"
                    "Done. Run `node src/app.js`.")
            return self._sse([text[i:i + 17] for i in range(0, len(text), 17)], usage)  # split mid-line on purpose
        self._sse(["Hello ", "from ", model], usage)


@pytest.fixture(autouse=True)
def cheap_cli_checks(monkeypatch):
    """The provider list also asks the real CLIs about themselves, which is slow and not what these tests are about."""
    for cls in (providers.Claude, providers.OpenCode, providers.Antigravity):
        monkeypatch.setattr(cls, "detect", lambda self: {"installed": True, "version": "0", "compatible": True, "missing_flags": [], "path": "x"})
        monkeypatch.setattr(cls, "auth_status", lambda self: {"logged_in": True, "account": None, "plan": None})
        monkeypatch.setattr(cls, "usage", lambda self: {"confidence": "unavailable", "unit": "", "used": None, "limit": None,
                                                        "resets_at": None, "label": "Usage unavailable", "read_at": None})


@pytest.fixture(scope="module")
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Mock)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


@pytest.fixture()
def prov(server, monkeypatch):
    """The Groq provider pointed at the mock server, with a fake key."""
    db.init()
    apiproviders.save_config({"overrides": {}, "custom": []})
    apiproviders.update_provider("groq", server + "/v1", "", "")
    monkeypatch.setattr(apiproviders, "get_key", lambda pid: "sk-test")
    apiproviders.install()
    providers._cache.clear()
    REQUESTS.clear()
    return providers.get("groq")


def run(p, prompt="hi", **kw):
    return list(p.stream(prompt, cwd=kw.pop("cwd", tempfile.mkdtemp()), **kw))


# ---------------------------------------------------------------- registry
def test_all_built_in_providers_are_registered_and_tiered():
    apiproviders.install()
    for pid in ("ollama", "openrouter", "deepseek", "xai", "openai", "groq", "mistral", "together", "lmstudio"):
        p = providers.get(pid)
        assert p.kind == "api" and p.tiered is True
    assert providers.get("claude").kind == "cli"


# ---------------------------------------------------------------- streaming text
def test_text_streaming_sends_the_key_and_returns_the_full_answer(prov):
    out = run(prov, model="mock-chat-mini")
    assert [e for e in out if e[0] == "delta"][0] == ("delta", "Hello ")
    assert out[-1] == ("final", "Hello from mock-chat-mini")
    req = REQUESTS[-1]
    assert req["auth"] == "Bearer sk-test" and req["path"] == "/v1/chat/completions"
    assert req["body"]["stream"] is True and req["body"]["messages"][-1]["content"] == "hi"


def test_tokens_are_counted_for_the_usage_meter(prov):
    db.x("DELETE FROM api_usage")
    run(prov, model="mock-chat-mini")
    run(prov, model="mock-chat-mini")
    providers._cache.clear()
    u = prov.usage()
    assert u["unit"] == "tokens" and u["confidence"] == "approx" and u["used"] == 32  # 2 calls x (11 + 5)


# ---------------------------------------------------------------- models
def test_models_are_listed_grouped_with_an_automatic_choice_first(prov):
    res = prov.models()
    ids = [m["id"] for m in res["models"]]
    assert ids[0] == "" and "mock-pro-large" in ids and "vendor/beta-pro" in ids
    grouped = {m["id"]: m["group"] for m in res["models"]}
    assert grouped["vendor/beta-pro"] == "vendor" and grouped["mock-chat-mini"] == "Models"


def test_quick_and_strong_models_are_chosen_automatically_and_embeddings_are_skipped(prov):
    # Hints are tried in order: "flash" outranks "mini" for a quick model, and "pro" is the first strong hint.
    assert prov.pick_model("fast") == "vendor/alpha-flash"
    assert prov.pick_model("strong") == "mock-pro-large"
    assert "embedding" not in prov.pick_model("fast") + prov.pick_model("strong")


def test_a_chosen_model_beats_the_automatic_one(prov):
    apiproviders.update_provider("groq", None, "vendor/alpha-flash", "vendor/beta-pro")
    assert prov.pick_model("fast") == "vendor/alpha-flash" and prov.pick_model("strong") == "vendor/beta-pro"
    out = run(prov)  # no model passed: the configured quick model is used
    assert REQUESTS[-1]["body"]["model"] == "vendor/alpha-flash" and out[-1][0] == "final"


# ---------------------------------------------------------------- errors and options
def test_a_rejected_key_gives_a_readable_message(prov):
    with pytest.raises(ProviderError) as e:
        run(prov, model="bad-key")
    assert "rejected the API key" in str(e.value) and "Incorrect API key" in str(e.value)


def test_unsupported_options_are_dropped_until_the_service_accepts_the_request(prov):
    out = run(prov, model="limit-model")
    assert out[-1] == ("final", "Hello from limit-model")
    bodies = [r["body"] for r in REQUESTS]
    assert len(bodies) >= 3 and "stream_options" in bodies[0]
    assert "stream_options" not in bodies[-1] and bodies[-1].get("max_tokens", 0) <= 4096


def test_stop_cancels_a_slow_answer_quickly(prov):
    cancel = threading.Event()
    t0 = time.time()
    got = []
    with pytest.raises(Cancelled):
        for kind, *rest in prov.stream("x", cwd=tempfile.mkdtemp(), model="slow-model", cancel=cancel):
            got.append(kind)
            if len(got) == 3:
                cancel.set()
    assert time.time() - t0 < 3


def test_a_local_server_that_is_not_running_is_reported_clearly(monkeypatch):
    db.init()
    apiproviders.save_config({"overrides": {}, "custom": []})
    apiproviders.update_provider("ollama", "http://127.0.0.1:9/v1", "m", "m")  # nothing listens on port 9
    apiproviders.install()
    providers._cache.clear()
    p = providers.get("ollama")
    assert p.detect()["installed"] is False and p.auth_status()["logged_in"] is False
    with pytest.raises(ProviderError) as e:
        run(p, model="m")
    assert "could not be reached" in str(e.value)


# ---------------------------------------------------------------- builds
def test_a_build_saves_files_safely_and_ignores_paths_outside_the_folder(prov):
    work = Path(tempfile.mkdtemp())
    out = run(prov, "Build it", cwd=str(work), mode="build", model="mock-pro-large")
    assert (work / "README.md").read_text() == "# Demo\n"
    assert (work / "src" / "app.js").read_text() == "console.log(1)\n"        # the code fence around it was removed
    assert not (work.parent / "evil.txt").exists()
    assert not Path("C:/Windows/evil.txt").exists() or Path("C:/Windows/evil.txt").stat().st_mtime < time.time() - 5
    logs = [r[0] for k, *r in out if k == "log"]
    assert "write_file README.md" in logs and "write_file src/app.js" in logs
    assert sum(1 for line in logs if line.startswith("skipped unsafe path")) == 2
    final = out[-1][1]
    assert final.startswith("Building now.") and "node src/app.js" in final
    assert "===FILE" in REQUESTS[-1]["body"]["messages"][-1]["content"]      # the file format was explained to the model
    assert REQUESTS[-1]["body"]["max_tokens"] == 16000


def test_a_build_that_stops_mid_file_keeps_the_finished_files_and_says_so(prov):
    work = Path(tempfile.mkdtemp())
    with pytest.raises(ProviderError) as e:
        run(prov, "Build it", cwd=str(work), mode="build", model="cut-off")
    assert "stopped before finishing b.txt" in str(e.value)
    assert (work / "a.txt").read_text() == "hello\n" and not (work / "b.txt").exists()


def test_a_build_with_no_files_is_an_error(prov):
    with pytest.raises(ProviderError) as e:
        run(prov, "Build it", cwd=tempfile.mkdtemp(), mode="build", model="no-files")
    assert "did not write any files" in str(e.value)


def test_file_block_parser_handles_text_split_anywhere():
    text = "intro\n===FILE: a/b.txt===\nline1\nline2\n===END FILE===\noutro"
    for size in (1, 3, 7, len(text)):
        fb = FileBlocks()
        done = []
        for i in range(0, len(text), size):
            done += fb.feed(text[i:i + size])
        done += fb.finish()
        assert done == [("a/b.txt", "line1\nline2\n")] and fb.prose == ["intro", "outro"], size


@pytest.mark.parametrize("raw,ok", [("src/a.js", "src/a.js"), ("./a.txt", "a.txt"), ("a\\b\\c.txt", "a/b/c.txt"), ("`x.md`", "x.md"),
                                    ("../a", None), ("a/../../b", None), ("/etc/passwd", None), ("C:\\x", None), ("", None), ("..", None)])
def test_safe_paths(raw, ok):
    assert safe_rel_path(raw) == ok


# ---------------------------------------------------------------- usage from the services themselves
def test_openrouter_reports_exact_spend_and_deepseek_its_balance(server, monkeypatch):
    db.init()
    apiproviders.save_config({"overrides": {}, "custom": []})
    apiproviders.update_provider("openrouter", server + "/v1", None, None)
    apiproviders.update_provider("deepseek", server + "/v1", None, None)
    monkeypatch.setattr(apiproviders, "get_key", lambda pid: "sk-test")
    apiproviders.install()
    providers._cache.clear()
    o = providers.get("openrouter").usage()
    assert o["unit"] == "usd" and o["used"] == 1.25 and o["limit"] == 10 and o["confidence"] == "exact"
    assert o["label"] == "Spent in total"  # the mock reports no weekly figure
    d = providers.get("deepseek").usage()
    assert d["unit"] == "balance" and d["used"] == 7.5 and d["label"] == "USD"


def test_verify_makes_a_real_test_call(prov):
    apiproviders.update_provider("groq", None, "mock-chat-mini", "mock-chat-mini")
    assert prov.verify()["ok"] is True
    apiproviders.update_provider("groq", None, "bad-key", "bad-key")
    res = prov.verify()
    assert res["ok"] is False and "rejected the API key" in res["error"]


# ---------------------------------------------------------------- endpoints
def test_key_endpoint_stores_the_key_and_reports_it(server, monkeypatch):
    store = {}
    db.init()
    apiproviders.save_config({"overrides": {}, "custom": []})
    monkeypatch.setattr(apiproviders, "set_key", lambda pid, k: store.update({pid: k}) or True)
    monkeypatch.setattr(apiproviders, "get_key", lambda pid: store.get(pid) or None)
    apiproviders.install()
    with TestClient(app) as c:
        before = next(p for p in c.get("/providers", headers=AUTH).json() if p["id"] == "xai")
        assert before["config"]["has_key"] is False and before["auth"]["logged_in"] is False and before["kind"] == "api"
        r = c.put("/api-providers/xai/key", json={"key": "  xai-secret-1234  "}, headers=AUTH).json()
        assert store["xai"] == "xai-secret-1234" and r["config"]["has_key"] is True
        assert r["auth"] == {"logged_in": True, "account": "…1234", "plan": "API key"}
        assert "xai-secret" not in json.dumps(r)                       # the key itself never comes back
        assert c.put("/api-providers/claude/key", json={"key": "x"}, headers=AUTH).status_code == 404


def test_configure_validates_the_address_and_saves_models(server):
    db.init()
    apiproviders.save_config({"overrides": {}, "custom": []})
    apiproviders.install()
    with TestClient(app) as c:
        assert c.put("/api-providers/ollama", json={"base_url": "localhost:11434"}, headers=AUTH).status_code == 400
        r = c.put("/api-providers/ollama", json={"base_url": "http://127.0.0.1:9/v1/", "model_fast": "llama3", "model_strong": "qwen"},
                  headers=AUTH).json()
        assert r["config"]["base_url"] == "http://127.0.0.1:9/v1" and r["defaults"] == {"fast": "llama3", "strong": "qwen"}


def test_custom_providers_can_be_added_used_and_removed(server, monkeypatch):
    db.init()
    apiproviders.save_config({"overrides": {}, "custom": []})
    monkeypatch.setattr(apiproviders, "set_key", lambda pid, k: True)
    apiproviders.install()
    with TestClient(app) as c:
        assert c.post("/api-providers", json={"label": "X", "base_url": server}, headers=AUTH).status_code == 400
        assert c.post("/api-providers", json={"label": "My Lab", "base_url": "ftp://x"}, headers=AUTH).status_code == 400
        r = c.post("/api-providers", json={"label": "My Lab", "base_url": server + "/v1", "needs_key": False}, headers=AUTH).json()
        pid = r["id"]
        assert pid == "custom-my-lab" and r["config"]["custom"] is True
        again = c.post("/api-providers", json={"label": "My Lab", "base_url": server + "/v1"}, headers=AUTH).json()
        assert again["id"] == "custom-my-lab-2"
        # it works as a session provider
        sid = c.post("/projects", json={"description": "Help farmers sell directly to buyers", "provider": pid}, headers=AUTH).json()["id"]
        assert c.patch(f"/projects/{sid}/session", json={"model_fast": "mock-chat-mini"}, headers=AUTH).status_code == 200
        # built-in providers cannot be removed; custom ones can, and their sessions move to a safe provider
        assert c.delete("/api-providers/xai", headers=AUTH).status_code == 400
        gone = c.delete(f"/api-providers/{pid}", headers=AUTH).json()
        assert gone["moved_to"] == "claude"
        st = c.get(f"/projects/{sid}", headers=AUTH).json()["project"]
        assert st["provider"] == "claude" and st["model_fast"] is None
        assert pid not in [p["id"] for p in c.get("/providers", headers=AUTH).json()]
        c.delete(f"/api-providers/{again['id']}", headers=AUTH)


def providers_when_ready(c, timeout=90):
    """/providers answers within about 1.5 s with "checking" placeholders for slow checks; wait until all are real."""
    end = time.time() + timeout
    while True:
        items = c.get("/providers", headers=AUTH).json()
        if not any(p.get("checking") for p in items) or time.time() > end:
            return items
        time.sleep(0.5)


def test_provider_list_describes_every_kind_for_the_ui():
    apiproviders.save_config({"overrides": {}, "custom": []})
    apiproviders.install()
    with TestClient(app) as c:
        info = {p["id"]: p for p in providers_when_ready(c)}
        assert info["claude"]["tiered"] is True and info["claude"]["kind"] == "cli" and "fast" in info["claude"]["defaults"]
        assert info["opencode"]["tiered"] is False and "single" in info["opencode"]["defaults"]
        assert info["deepseek"]["config"]["key_url"].startswith("https://") and info["deepseek"]["config"]["needs_key"] is True
        assert info["ollama"]["config"]["needs_key"] is False and info["ollama"]["config"]["local"] is True


def test_sessions_use_the_quick_and_strong_model_of_an_api_provider(prov):
    from app import pipeline
    p = {"model_fast": "vendor/alpha-flash", "model_strong": "vendor/beta-pro"}
    assert pipeline._model_for(p, prov, "fast") == "vendor/alpha-flash"
    assert pipeline._model_for(p, prov, "strong") == "vendor/beta-pro"
    assert pipeline._model_for({}, prov, "fast") is None  # nothing chosen for the session: the provider default applies


def test_a_keyless_custom_provider_still_shows_its_token_usage(server):
    db.init()
    apiproviders.save_config({"overrides": {}, "custom": []})
    db.x("DELETE FROM api_usage")
    pid = apiproviders.add_custom("Lab", server + "/v1", needs_key=False)
    p = providers.get(pid)
    assert p.usage()["used"] == 0 and p.usage()["unit"] == "tokens"   # a known zero, not "unavailable"
    list(p.stream("hi", cwd=tempfile.mkdtemp(), model="mock-chat-mini"))
    providers._cache.clear()
    assert p.usage()["used"] == 16
    apiproviders.remove_custom(pid)
