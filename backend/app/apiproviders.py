"""API providers: any service that speaks the OpenAI-compatible chat protocol.

Ollama, OpenRouter, DeepSeek, Grok (xAI), OpenAI, Groq, Mistral, Together AI and LM Studio are built in, and a
"Custom" provider covers anything else with a base URL. API keys live in the operating system's keyring, never
in the database, and are only ever sent to that provider's own address.

These providers have no tools of their own, so a build asks the model to write each file in a fixed format and
the adapter saves the files itself, refusing any path that leaves the build folder.
"""
from __future__ import annotations

import json
import queue
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Iterator, Optional

import httpx

from . import db, providers
from .providers import Provider, _cached, _verified
from .runner import Cancelled, ProviderError

PRESETS: list[dict] = [
    {"id": "ollama", "label": "Ollama", "base_url": "http://127.0.0.1:11434/v1", "needs_key": False, "local": True,
     "key_url": "https://ollama.com/download"},
    {"id": "openrouter", "label": "OpenRouter", "base_url": "https://openrouter.ai/api/v1", "needs_key": True,
     "key_url": "https://openrouter.ai/keys"},
    {"id": "deepseek", "label": "DeepSeek", "base_url": "https://api.deepseek.com/v1", "needs_key": True,
     "key_url": "https://platform.deepseek.com/api_keys"},
    {"id": "xai", "label": "Grok (xAI)", "base_url": "https://api.x.ai/v1", "needs_key": True,
     "key_url": "https://console.x.ai"},
    {"id": "openai", "label": "OpenAI", "base_url": "https://api.openai.com/v1", "needs_key": True,
     "key_url": "https://platform.openai.com/api-keys"},
    {"id": "groq", "label": "Groq", "base_url": "https://api.groq.com/openai/v1", "needs_key": True,
     "key_url": "https://console.groq.com/keys"},
    {"id": "mistral", "label": "Mistral", "base_url": "https://api.mistral.ai/v1", "needs_key": True,
     "key_url": "https://console.mistral.ai/api-keys"},
    {"id": "together", "label": "Together AI", "base_url": "https://api.together.xyz/v1", "needs_key": True,
     "key_url": "https://api.together.ai/settings/api-keys"},
    {"id": "lmstudio", "label": "LM Studio", "base_url": "http://127.0.0.1:1234/v1", "needs_key": False, "local": True,
     "key_url": "https://lmstudio.ai"},
]
PRESET_IDS = {p["id"] for p in PRESETS}
KEYRING_SERVICE = "council"
CONFIG_KEY = "api_providers"

# Model names that are not chat models, and hints for choosing a quick or a strong default.
NOT_CHAT = ("embed", "whisper", "tts", "image", "moderation", "guard", "rerank", "audio", "dall-e", "transcribe", "vision-preview")
FAST_HINTS = ("flash-lite", "flash", "mini", "lite", "haiku", "small", "instant", "8b", "chat", "turbo")
STRONG_HINTS = ("pro", "opus", "sonnet", "large", "reasoner", "grok-4", "70b", "405b", "gpt-5", "r1")

FILE_START = re.compile(r"^===FILE:\s*(.+?)\s*===\s*$")
FILE_END = "===END FILE==="
BUILD_SUFFIX = """

IMPORTANT FOR THIS RUN: you have no tools and cannot run commands. Ignore any instruction above about a Write
tool. Write every file in exactly this format, one after another, with no markdown fences around file contents:

===FILE: relative/path/to/file.ext===
the full contents of the file
===END FILE===

Use relative paths only. After the last file, write a short summary of what you built and how to run it."""
SYSTEM = "You are a precise assistant. Follow the instructions exactly. When asked for JSON, reply with only the JSON."


# ------------------------------------------------------------------ configuration and keys
def load_config() -> dict:
    try:
        row = db.one("SELECT value FROM settings WHERE key=?", (CONFIG_KEY,))
        cfg = json.loads(row["value"]) if row else {}
    except (ValueError, sqlite3.Error):  # no database yet on the very first launch
        cfg = {}
    cfg.setdefault("overrides", {})
    cfg.setdefault("custom", [])
    return cfg


def save_config(cfg: dict) -> None:
    db.x("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (CONFIG_KEY, json.dumps(cfg)))


def get_key(pid: str) -> Optional[str]:
    try:
        import keyring
        return keyring.get_password(KEYRING_SERVICE, f"api:{pid}")
    except Exception:
        return None


def set_key(pid: str, key: str) -> bool:
    try:
        import keyring
        if key:
            keyring.set_password(KEYRING_SERVICE, f"api:{pid}", key)
        else:
            try:
                keyring.delete_password(KEYRING_SERVICE, f"api:{pid}")
            except Exception:
                pass
        return True
    except Exception:
        return False


def safe_rel_path(raw: str) -> Optional[str]:
    """A file path the model wrote, made safe: relative, inside the build folder, no drive or parent parts."""
    p = raw.strip().strip("`\"'").replace("\\", "/")
    if not p or len(p) > 200 or p.startswith("/") or re.match(r"^[A-Za-z]:", p) or "\x00" in p:
        return None
    parts = [x for x in p.split("/") if x not in ("", ".")]
    if not parts or any(x == ".." for x in parts):
        return None
    return "/".join(parts)


class FileBlocks:
    """Reads ===FILE: path=== ... ===END FILE=== blocks from streamed text, one finished file at a time."""

    def __init__(self):
        self.buf = ""
        self.path: Optional[str] = None
        self.lines: list[str] = []
        self.prose: list[str] = []

    def feed(self, text: str) -> list[tuple[str, str]]:
        self.buf += text
        done: list[tuple[str, str]] = []
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            self._line(line.rstrip("\r"), done)
        return done

    def finish(self) -> list[tuple[str, str]]:
        done: list[tuple[str, str]] = []
        if self.buf:
            self._line(self.buf.rstrip("\r"), done)
            self.buf = ""
        return done

    def _line(self, line: str, done: list) -> None:
        if self.path is None:
            m = FILE_START.match(line.strip())
            if m:
                self.path, self.lines = m.group(1), []
            elif line.strip():
                self.prose.append(line)
            return
        if line.strip() == FILE_END:
            body = self.lines
            if body and body[0].lstrip().startswith("```"):
                body = body[1:]
            if body and body[-1].strip() == "```":
                body = body[:-1]
            done.append((self.path, "\n".join(body) + ("\n" if body else "")))
            self.path, self.lines = None, []
        else:
            self.lines.append(line)

    @property
    def unfinished(self) -> Optional[str]:
        return self.path


def _pick(models: list[str], hints: tuple, avoid: tuple = NOT_CHAT) -> str:
    chat = [m for m in models if not any(a in m.lower() for a in avoid)]
    for h in hints:
        for m in chat:
            if h in m.lower():
                return m
    return chat[0] if chat else (models[0] if models else "")


# ------------------------------------------------------------------ the provider
class ApiProvider(Provider):
    kind = "api"
    tiered = True
    binary = ""

    def __init__(self, preset: dict, custom: bool = False):
        self.id = preset["id"]
        self.label = preset["label"]
        self.preset = preset
        self.custom = custom

    # ---- configuration
    @property
    def cfg(self) -> dict:
        return load_config()["overrides"].get(self.id, {})

    @property
    def base_url(self) -> str:
        return (self.cfg.get("base_url") or self.preset["base_url"]).rstrip("/")

    @property
    def needs_key(self) -> bool:
        return bool(self.preset.get("needs_key", True))

    @property
    def local(self) -> bool:
        return bool(self.preset.get("local"))

    def key(self) -> Optional[str]:
        return get_key(self.id)

    def _headers(self) -> dict:
        h = {"Content-Type": "application/json", "User-Agent": "200-ok"}
        k = self.key()
        if k:
            h["Authorization"] = f"Bearer {k}"
        if self.id == "openrouter":
            h["X-Title"] = "200 OK"
        return h

    def _root(self) -> str:
        return re.sub(r"/v1$", "", self.base_url)

    def exe(self) -> Optional[str]:
        return None

    def extra(self) -> dict:
        c = self.cfg
        return {"kind": "api", "tiered": True,
                "defaults": {"fast": c.get("model_fast", ""), "strong": c.get("model_strong", "")},
                "config": {"base_url": self.base_url, "default_base_url": self.preset["base_url"], "custom": self.custom,
                           "needs_key": self.needs_key, "has_key": bool(self.key()), "key_url": self.preset.get("key_url", ""),
                           "local": self.local}}

    # ---- detection and sign-in
    def _reachable(self) -> bool:
        def go():
            try:
                with httpx.Client(timeout=1.5) as c:
                    r = c.get(self.base_url + "/models", headers=self._headers())
                return {"ok": r.status_code < 500}
            except Exception:
                return {"ok": False}
        return _cached(f"reach:{self.id}", 20, go)["ok"]

    def detect(self) -> dict:
        # Cloud services need no install; a local server counts as installed when it answers.
        up = self._reachable() if self.local else True
        return {"installed": up, "version": None, "compatible": True, "missing_flags": [], "path": self.base_url}

    def auth_status(self) -> dict:
        if self.needs_key:
            k = self.key()
            return {"logged_in": bool(k), "account": ("…" + k[-4:]) if k else None, "plan": "API key"}
        up = self._reachable()
        return {"logged_in": up, "account": self.base_url, "plan": "Local server"}

    def login_command(self):
        raise NotImplementedError

    # ---- usage
    def usage(self) -> dict:
        def go():
            empty = {"confidence": "unavailable", "unit": "", "used": None, "limit": None, "resets_at": None,
                     "label": "Usage unavailable", "read_at": None}
            try:
                if self.id == "openrouter" and self.key():
                    with httpx.Client(timeout=10) as c:
                        d = c.get(self.base_url + "/auth/key", headers=self._headers()).json().get("data", {})
                    weekly = d.get("usage_weekly")  # newer accounts report a weekly figure; older ones only the total
                    return {"confidence": "exact", "unit": "usd", "used": float(weekly if weekly is not None else (d.get("usage") or 0)),
                            "limit": float(d["limit"]) if d.get("limit") else None, "resets_at": None,
                            "read_at": time.time(),
                            "label": "Spent in the last 7 days" if weekly is not None else "Spent in total"}
                if self.id == "deepseek" and self.key():
                    with httpx.Client(timeout=10) as c:
                        d = c.get(self._root() + "/user/balance", headers=self._headers()).json()
                    info = (d.get("balance_infos") or [{}])[0]
                    return {"confidence": "exact", "unit": "balance", "used": float(info.get("total_balance") or 0),
                            "limit": None, "resets_at": None, "read_at": time.time(), "label": info.get("currency") or "USD"}
            except Exception:
                pass
            # Everyone else: count the tokens this app sent and received (an approximation, and the only data we have).
            since = time.time() - 7 * 86400
            row = db.one("SELECT COALESCE(SUM(tokens_in + tokens_out), 0) AS n FROM api_usage WHERE provider=? AND at>?",
                         (self.id, since)) or {"n": 0}
            if self.needs_key and not self.key():  # nothing to report before a key is set
                return empty
            return {"confidence": "approx", "unit": "tokens", "used": float(row["n"]), "limit": None, "resets_at": None,
                    "read_at": time.time(), "label": "Tokens used by 200 OK in the last 7 days"}
        return _cached(f"usage:{self.id}", 60, go)

    # ---- models
    def models(self) -> dict:
        def go():
            try:
                with httpx.Client(timeout=15) as c:
                    r = c.get(self.base_url + "/models", headers=self._headers())
                if r.status_code in (401, 403):
                    return {"models": [], "source": "cli", "error": "The API key was rejected."}
                r.raise_for_status()
                data = r.json().get("data") or r.json().get("models") or []
            except Exception as e:  # noqa: BLE001
                return {"models": [], "source": "cli", "error": f"Could not list models: {str(e)[:120]}"}
            ids = sorted({(m.get("id") or m.get("name") or "") for m in data if isinstance(m, dict)} - {""})
            models = [{"id": "", "label": "Automatic (best match)", "group": "Default"}]
            for mid in ids:
                group = mid.split("/", 1)[0] if "/" in mid else "Models"
                models.append({"id": mid, "label": mid.split("/", 1)[1] if "/" in mid else mid, "group": group})
            return {"models": models, "source": "cli"}
        res = _cached(f"models:{self.id}", 600, go)
        return res

    def _model_ids(self) -> list[str]:
        return [m["id"] for m in self.models().get("models", []) if m["id"]]

    def pick_model(self, tier: str) -> str:
        c = self.cfg
        chosen = c.get("model_strong" if tier == "strong" else "model_fast")
        if chosen:
            return chosen
        ids = self._model_ids()
        if not ids:
            raise ProviderError(f"{self.label} has no models to use. Check the address and the key in Settings.")
        return _pick(ids, STRONG_HINTS if tier == "strong" else FAST_HINTS)

    # ---- calling the model
    def _post(self, payload: dict, cancel: Optional[threading.Event], deadline: Optional[float]) -> Iterator[dict]:
        """POST a streaming chat request; yield each decoded event. Runs the network in a thread so Stop is instant."""
        q: "queue.Queue[tuple]" = queue.Queue()
        stop = threading.Event()

        def work():
            try:
                with httpx.Client(timeout=httpx.Timeout(connect=15, read=180, write=30, pool=15)) as c:
                    with c.stream("POST", self.base_url + "/chat/completions", json=payload, headers=self._headers()) as r:
                        if r.status_code >= 400:
                            body = r.read().decode("utf-8", errors="replace")
                            q.put(("http", r.status_code, body))
                            return
                        for line in r.iter_lines():
                            if stop.is_set():
                                return
                            line = line.strip()
                            if not line.startswith("data:"):
                                continue
                            data = line[5:].strip()
                            if data == "[DONE]":
                                break
                            try:
                                q.put(("evt", json.loads(data)))
                            except ValueError:
                                continue
                q.put(("end",))
            except Exception as e:  # noqa: BLE001
                q.put(("exc", e))

        threading.Thread(target=work, daemon=True).start()
        try:
            while True:
                if cancel is not None and cancel.is_set():
                    raise Cancelled("stopped")
                if deadline and time.time() > deadline:
                    raise ProviderError("The request timed out.")
                try:
                    item = q.get(timeout=0.25)
                except queue.Empty:
                    continue
                if item[0] == "evt":
                    yield item[1]
                elif item[0] == "end":
                    return
                elif item[0] == "http":
                    raise _HttpError(item[1], item[2])
                else:
                    raise ProviderError(f"{self.label} could not be reached: {str(item[1])[:160]}")
        finally:
            stop.set()

    def _explain(self, e: "_HttpError") -> str:
        msg = ""
        try:
            d = json.loads(e.body)
            err = d.get("error", d)
            msg = (err.get("message") if isinstance(err, dict) else str(err)) or d.get("detail") or ""
        except ValueError:
            msg = e.body[:200]
        if e.status in (401, 403):
            return f"{self.label} rejected the API key ({e.status}). Check it in Settings. {str(msg)[:160]}".strip()
        if e.status == 404:
            return f"{self.label} does not know that model or address ({e.status}). {str(msg)[:160]}".strip()
        if e.status == 429:
            return f"{self.label} is rate limiting or out of credit ({e.status}). {str(msg)[:160]}".strip()
        return f"{self.label} returned an error ({e.status}): {str(msg)[:240]}".strip()

    def stream(self, prompt, *, cwd, mode="text", tier="fast", cancel=None, timeout=None, model=None):
        model = model or self.pick_model(tier)
        build = mode == "build"
        user = prompt + (BUILD_SUFFIX if build else "")
        base = {"model": model, "stream": True,
                "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]}
        deadline = time.time() + timeout if timeout else None
        # Some services reject a large max_tokens or the usage option; step down until one is accepted.
        attempts = [{"max_tokens": 16000 if build else 8192, "stream_options": {"include_usage": True}},
                    {"max_tokens": 8192}, {"max_tokens": 4096}, {}]
        last_err: Optional[_HttpError] = None
        for extra in attempts:
            blocks = FileBlocks() if build else None
            text_parts: list[str] = []
            written = 0
            try:
                for evt in self._post({**base, **extra}, cancel, deadline):
                    if evt.get("error"):
                        err = evt["error"]
                        raise ProviderError(f"{self.label}: {err.get('message') if isinstance(err, dict) else err}")
                    usage = evt.get("usage")
                    if usage:
                        self._record(usage)
                    for ch in evt.get("choices") or []:
                        delta = (ch.get("delta") or {}).get("content")
                        if not delta:
                            continue
                        yield ("delta", delta)
                        if blocks is not None:
                            for path, body in blocks.feed(delta):
                                rel = safe_rel_path(path)
                                if not rel:
                                    yield ("log", f"skipped unsafe path {path}")
                                    continue
                                target = Path(cwd) / rel
                                target.parent.mkdir(parents=True, exist_ok=True)
                                target.write_text(body, encoding="utf-8")
                                written += 1
                                yield ("log", f"write_file {rel}")
                        else:
                            text_parts.append(delta)
                if blocks is not None:
                    for path, body in blocks.finish():
                        rel = safe_rel_path(path)
                        if rel:
                            target = Path(cwd) / rel
                            target.parent.mkdir(parents=True, exist_ok=True)
                            target.write_text(body, encoding="utf-8")
                            written += 1
                            yield ("log", f"write_file {rel}")
                    if blocks.unfinished:
                        raise ProviderError(f"The model stopped before finishing {blocks.unfinished}. Try again, or choose a model that can write longer answers.")
                    if written == 0:
                        raise ProviderError("The model did not write any files. Try again, or choose a stronger model.")
                    yield ("final", "\n".join(blocks.prose).strip())
                else:
                    yield ("final", "".join(text_parts).strip())
                return
            except _HttpError as e:
                last_err = e
                param_problem = e.status in (400, 422) and re.search(r"max_tokens|stream_options|max_completion", e.body, re.I)
                if param_problem and extra != attempts[-1]:
                    continue  # try the next, more cautious set of options
                raise ProviderError(self._explain(e))
        if last_err:
            raise ProviderError(self._explain(last_err))

    def _record(self, usage: dict) -> None:
        try:
            db.x("INSERT INTO api_usage(provider,tokens_in,tokens_out,at) VALUES(?,?,?,?)",
                 (self.id, int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0), time.time()))
        except Exception:
            pass


class _HttpError(Exception):
    def __init__(self, status: int, body: str):
        super().__init__(f"HTTP {status}")
        self.status, self.body = status, body


# ------------------------------------------------------------------ registry
def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:24] or "provider"


def all_providers() -> list[ApiProvider]:
    cfg = load_config()
    out = [ApiProvider(p) for p in PRESETS]
    for c in cfg["custom"]:
        out.append(ApiProvider({"id": c["id"], "label": c["label"], "base_url": c["base_url"],
                                "needs_key": c.get("needs_key", True), "key_url": ""}, custom=True))
    return out


def install() -> None:
    """Put the API providers into the shared registry (call again after the configuration changes)."""
    for pid in [k for k, v in providers.PROVIDERS.items() if getattr(v, "kind", "") == "api"]:
        providers.PROVIDERS.pop(pid, None)
    for p in all_providers():
        providers.PROVIDERS[p.id] = p
    for k in [k for k in providers._cache if k.split(":", 1)[-1] in providers.PROVIDERS]:
        providers._cache.pop(k, None)


def add_custom(label: str, base_url: str, needs_key: bool = True) -> str:
    cfg = load_config()
    taken = PRESET_IDS | {c["id"] for c in cfg["custom"]}
    base = f"custom-{_slug(label)}"
    pid, n = base, 2
    while pid in taken:
        pid, n = f"{base}-{n}", n + 1
    cfg["custom"].append({"id": pid, "label": label.strip()[:40], "base_url": base_url.strip().rstrip("/"), "needs_key": needs_key})
    save_config(cfg)
    install()
    return pid


def remove_custom(pid: str) -> bool:
    cfg = load_config()
    if not any(c["id"] == pid for c in cfg["custom"]):
        return False
    cfg["custom"] = [c for c in cfg["custom"] if c["id"] != pid]
    cfg["overrides"].pop(pid, None)
    save_config(cfg)
    set_key(pid, "")
    install()
    return True


def update_provider(pid: str, base_url: Optional[str], model_fast: Optional[str], model_strong: Optional[str]) -> None:
    cfg = load_config()
    o = cfg["overrides"].setdefault(pid, {})
    if base_url is not None:
        b = base_url.strip().rstrip("/")
        if b:
            o["base_url"] = b
        else:
            o.pop("base_url", None)
    for k, v in (("model_fast", model_fast), ("model_strong", model_strong)):
        if v is not None:
            if v.strip():
                o[k] = v.strip()
            else:
                o.pop(k, None)
    save_config(cfg)
    for k in [k for k in providers._cache if k.endswith(f":{pid}")]:
        providers._cache.pop(k, None)
    _verified.pop(pid, None)
