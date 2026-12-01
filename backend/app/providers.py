"""Provider adapters: Claude Code, Antigravity, OpenCode.

Each adapter can: detect() the CLI, report auth_status() and usage(), and
stream() a prompt, yielding tuples:
    ("delta", text)  streamed text
    ("log", text)    progress line (tool use etc.)
    ("usage", dict)  usage reading seen in the stream
    ("final", text)  the complete reply
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

from . import db
from .runner import ProcError, resolve_exe, run_stream, run_text

ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_cache: dict[str, tuple[float, dict]] = {}


_refreshing: set[str] = set()
_verified: dict[str, dict] = {}  # last real test call per provider: {"ok", "error", "checked_at"}


def _cached(key: str, ttl: float, fn):
    """Stale-while-revalidate: slow CLI checks never block the UI once warmed up."""
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    if hit:
        if key not in _refreshing:
            _refreshing.add(key)

            def refresh():
                try:
                    new = fn()
                    if not (isinstance(new, dict) and new.get("error")):
                        _cache[key] = (time.time(), new)  # never keep a failed check
                except Exception:
                    pass
                finally:
                    _refreshing.discard(key)
            threading.Thread(target=refresh, daemon=True).start()
        return hit[1]
    val = fn()
    if not (isinstance(val, dict) and val.get("error")):
        _cache[key] = (time.time(), val)
    return val


def warm_up() -> None:
    """Fill the caches at startup so the first /providers call is fast, then test each provider once."""
    # Nothing is running yet, so any throwaway Antigravity home from an earlier session (the app quit mid-call) can go.
    for old in (db.DATA_DIR / "agy").glob("home-*"):
        shutil.rmtree(old, ignore_errors=True)
    ready = []
    for p in PROVIDERS.values():
        try:
            if p.detect()["installed"]:
                p.auth_status()
                p.usage()
                # API providers are only tested when asked to (a test call may cost a little).
                if p.auth_status().get("logged_in") and p.kind == "cli":
                    ready.append(p)
        except Exception:
            pass
    try:  # the model list (with the free models first) takes several seconds, so have it ready before it is needed
        if PROVIDERS.get("opencode") and PROVIDERS["opencode"].detect()["installed"]:
            threading.Thread(target=PROVIDERS["opencode"].models, daemon=True).start()
    except Exception:
        pass
    # No test call is sent at startup: it started one CLI process per provider and used a little of each plan.
    # The sidebar's refresh button (or Settings) runs the real test when you ask for it.


def _help_has(argv: list[str], needles: list[str]) -> tuple[bool, list[str]]:
    try:
        # Some CLIs print --help to stderr, so capture both streams.
        proc = subprocess.run(argv, capture_output=True, timeout=20, stdin=subprocess.DEVNULL,
                              creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        out = (proc.stdout + proc.stderr).decode("utf-8", errors="replace")
    except Exception:
        return False, needles
    missing = [n for n in needles if n not in out]
    return not missing, missing


class Provider:
    id = ""
    label = ""
    binary = ""
    kind = "cli"       # "cli" for command-line tools, "api" for services reached over HTTP
    tiered = False     # True when a session can pick a quick model and a strong model

    def extra(self) -> dict:
        """What the UI needs besides status: the kind, whether models are tiered, and the default models."""
        s = db.get_settings()
        if self.tiered:
            return {"kind": self.kind, "tiered": True,
                    "defaults": {"fast": s.get(f"{self.id}_model_fast", ""), "strong": s.get(f"{self.id}_model_strong", "")}}
        return {"kind": self.kind, "tiered": False, "defaults": {"single": s.get(f"{self.id}_model", "")}}

    def exe(self) -> Optional[str]:
        return resolve_exe(self.binary)

    def version(self) -> Optional[str]:
        exe = self.exe()
        if not exe:
            return None
        try:
            out = run_text([exe, "--version"], timeout=20).strip().splitlines()
            return out[0].strip() if out else None
        except Exception:
            return None

    def required_flags(self) -> tuple[list[str], list[str]]:
        raise NotImplementedError

    def detect(self) -> dict:
        def go():
            exe = self.exe()
            if not exe:
                return {"installed": False, "version": None, "compatible": False,
                        "missing_flags": [], "path": None}
            argv, needles = self.required_flags()
            ok, missing = _help_has(argv, needles)
            return {"installed": True, "version": self.version(), "compatible": ok,
                    "missing_flags": missing, "path": exe}
        return _cached(f"detect:{self.id}", 120, go)

    def auth_status(self) -> dict:
        raise NotImplementedError

    def usage(self) -> dict:
        return {"confidence": "unavailable", "unit": "", "used": None, "limit": None,
                "resets_at": None, "label": "Usage unavailable", "read_at": None}

    def refresh_usage(self) -> dict:
        return self.usage()

    def verify(self) -> dict:
        """Send a tiny real prompt, so "logged in" also means "can actually answer"."""
        from .runs import friendly_error
        try:
            for _ in self.stream("Reply with the single word ok.", cwd=str(db.DATA_DIR), mode="text",
                                 tier="fast", timeout=90):
                pass
            res = {"ok": True, "error": None}
        except Exception as e:  # noqa: BLE001
            res = {"ok": False, "error": friendly_error(e)}
        res["checked_at"] = time.time()
        _verified[self.id] = res
        return res

    def login_command(self) -> list[str]:
        raise NotImplementedError

    def models(self) -> dict:
        """{"models": [{"id", "label", "group"}], "source": "cli" | "built-in"}"""
        return {"models": [], "source": "built-in"}

    def stream(self, prompt: str, *, cwd: str, mode: str = "text", tier: str = "fast",
               cancel: Optional[threading.Event] = None,
               timeout: Optional[float] = None, model: Optional[str] = None) -> Iterator[tuple]:
        raise NotImplementedError


# ------------------------------------------------------------------ Claude
class Claude(Provider):
    id, label, binary = "claude", "Claude Code", "claude"
    tiered = True

    def required_flags(self):
        return [self.exe() or "claude", "--help"], [
            "--output-format", "--include-partial-messages", "--setting-sources",
            "--permission-mode", "--tools"]

    def auth_status(self) -> dict:
        def go():
            exe = self.exe()
            if not exe:
                return {"logged_in": False, "account": None, "plan": None}
            try:
                data = json.loads(run_text([exe, "auth", "status"], timeout=30))
                return {"logged_in": bool(data.get("loggedIn")), "account": data.get("email"),
                        "plan": data.get("subscriptionType")}
            except Exception as e:
                return {"logged_in": False, "account": None, "plan": None, "error": str(e)[:200]}
        return _cached("auth:claude", 60, go)

    def _store_usage(self, info: dict) -> None:
        wins = info.get("unifiedWindows") or {}
        five = wins.get("five_hour") or {}
        seven = wins.get("seven_day") or {}
        if "utilization" not in five:
            return
        db.x(
            "INSERT INTO usage_readings(provider,used,lim,unit,confidence,resets_at,detail,read_at)"
            " VALUES(?,?,?,?,?,?,?,?)",
            ("claude", round(five["utilization"] * 100, 1), 100, "pct", "exact",
             five.get("resetsAt"),
             json.dumps({"seven_day": seven.get("utilization"), "seven_day_resets": seven.get("resetsAt")}),
             db.now()),
        )

    def usage(self) -> dict:
        row = db.one("SELECT * FROM usage_readings WHERE provider='claude' ORDER BY id DESC LIMIT 1")
        if not row:
            return super().usage() | {"label": "No reading yet. Refresh to check."}
        detail = json.loads(row["detail"] or "{}")
        return {"confidence": row["confidence"], "unit": "pct", "used": row["used"], "limit": 100,
                "resets_at": row["resets_at"], "read_at": row["read_at"],
                "label": "5-hour window", "seven_day": detail.get("seven_day"),
                "stale": time.time() - (row["read_at"] or 0) > 600}

    def refresh_usage(self) -> dict:
        # A tiny haiku call: the CLI emits a rate_limit_event with exact utilisation.
        try:
            for _ in self.stream("Reply with the single word ok.", cwd=str(db.DATA_DIR),
                                 mode="text", tier="fast", timeout=60):
                pass
        except Exception:
            pass
        return self.usage()

    def login_command(self):
        return [self.exe() or "claude", "auth", "login"]

    def models(self) -> dict:
        # The Claude CLI cannot list models, so these are the aliases it accepts plus known versions.
        return {"source": "built-in", "models": [
            {"id": "haiku", "label": "Haiku (fast, latest)", "group": "Latest"},
            {"id": "sonnet", "label": "Sonnet (balanced, latest)", "group": "Latest"},
            {"id": "opus", "label": "Opus (strongest, latest)", "group": "Latest"},
            {"id": "claude-haiku-5-5", "label": "Haiku 5.5", "group": "Specific versions"},
            {"id": "claude-sonnet-5-5", "label": "Sonnet 5.5", "group": "Specific versions"},
            {"id": "claude-opus-5-5", "label": "Opus 5.5", "group": "Specific versions"},
            {"id": "claude-fable-5-2", "label": "Fable 5.2", "group": "Specific versions"},
        ]}

    def stream(self, prompt, *, cwd, mode="text", tier="fast", cancel=None, timeout=None, model=None):
        s = db.get_settings()
        model = model or (s["claude_model_strong"] if tier == "strong" else s["claude_model_fast"])
        argv = [self.exe() or "claude", "-p", "--output-format", "stream-json", "--verbose",
                "--include-partial-messages", "--setting-sources", "", "--strict-mcp-config"]
        if model:
            argv += ["--model", model]
        if mode == "build":
            argv += ["--permission-mode", "acceptEdits", "--tools", "Write,Edit,Read",
                     "--allowedTools", "Write,Edit,Read"]
        else:
            argv += ["--tools", ""]
        final = None
        streamed = False
        for line in run_stream(argv, stdin_text=prompt, cwd=cwd, cancel=cancel, timeout=timeout):
            try:
                o = json.loads(line)
            except ValueError:
                continue
            t = o.get("type")
            if t == "stream_event":
                ev = o.get("event", {})
                if ev.get("type") == "content_block_delta" and ev["delta"].get("type") == "text_delta":
                    streamed = True
                    yield ("delta", ev["delta"]["text"])
            elif t == "assistant" and mode == "build":
                for block in o.get("message", {}).get("content", []):
                    if block.get("type") == "tool_use":
                        inp = block.get("input", {})
                        yield ("log", f"{block.get('name')} {inp.get('file_path', '')}".strip())
            elif t == "rate_limit_event":
                info = o.get("rate_limit_info", {})
                self._store_usage(info)
                yield ("usage", info)
            elif t == "result":
                if o.get("is_error"):
                    raise ProcError(str(o.get("result") or "Claude reported an error"))
                final = o.get("result") or ""
        yield ("final", final or "")


# ---------------------------------------------------------------- OpenCode
class OpenCode(Provider):
    id, label, binary = "opencode", "OpenCode", "opencode"

    def required_flags(self):
        return [self.exe() or "opencode", "run", "--help"], ["--format", "--model", "--file"]

    def auth_status(self) -> dict:
        def go():
            exe = self.exe()
            if not exe:
                return {"logged_in": False, "account": None, "plan": None}
            try:
                out = ANSI.sub("", run_text([exe, "auth", "list"], timeout=30))
                # With no console the CLI prints "•" instead of "●", so accept both,
                # and only read the Credentials block (stop at the Environment block).
                providers = []
                for ln in out.splitlines():
                    if "Environment" in ln:
                        break
                    m = re.match(r"^\W*[●•]\s+(.+?)\s*$", ln)
                    if m:
                        providers.append(m.group(1).rsplit(" ", 1)[0])
                return {"logged_in": bool(providers), "account": ", ".join(providers) or None,
                        "plan": f"{len(providers)} credentials"}
            except Exception as e:
                return {"logged_in": False, "account": None, "plan": None, "error": str(e)[:200]}
        return _cached("auth:opencode", 60, go)

    def usage(self) -> dict:
        def go():
            exe = self.exe()
            base = super(OpenCode, self).usage()
            if not exe:
                return base
            try:
                out = ANSI.sub("", run_text([exe, "stats", "--days", "7"], timeout=40))
                m = re.search(r"Total Cost\s*│?\s*\$([0-9.]+)", out)
                if m:
                    return {"confidence": "exact", "unit": "usd", "used": float(m.group(1)),
                            "limit": None, "resets_at": None, "read_at": time.time(),
                            "label": "Spent in the last 7 days"}
            except Exception:
                pass
            return base
        return _cached("usage:opencode", 120, go)

    def login_command(self):
        return [self.exe() or "opencode", "auth", "login"]

    def models(self) -> dict:
        """Every model OpenCode knows, with the free ones (zero cost for input and output) listed first."""
        def go():
            exe = self.exe()
            if not exe:
                return {"models": [], "source": "cli"}
            # --verbose prints each model's metadata, including its cost, as a JSON block after its id.
            out = ANSI.sub("", run_text([exe, "models", "--verbose"], timeout=90))
            heads = list(re.finditer(r"^([\w.-]+/\S+)[ \t]*$", out, re.M))
            if not heads:
                return {"models": [], "source": "cli", "error": "no models listed"}
            account = (self.auth_status().get("account") or "")
            norm = lambda s: re.sub(r"[^a-z0-9]", "", s.lower())  # noqa: E731
            have = {norm(a) for a in account.split(",") if a.strip()}
            models = []
            for i, h in enumerate(heads):
                mid = h.group(1)
                try:
                    meta = json.loads(out[h.end(): heads[i + 1].start() if i + 1 < len(heads) else len(out)].strip() or "{}")
                except ValueError:
                    meta = {}  # no metadata: treat as paid, never as free
                cost = meta.get("cost") or {}
                chat = ((meta.get("capabilities") or {}).get("output") or {}).get("text", True)
                free = (cost.get("input") == 0 and cost.get("output") == 0 and chat is not False
                        and meta.get("status", "active") != "deprecated")
                prov, name = mid.split("/", 1)
                if free and re.search(r"(?:^|[-/_.])(lyria|imagen|image|veo|tts|audio|embed|embedding|whisper|music|live)(?:$|[-/_.:])", mid.lower()):
                    free = False  # music, image, speech and embedding models are not for writing plans
                if free and prov == "openrouter" and not (mid.endswith(":free") or mid == "openrouter/openrouter/free"):
                    free = False  # OpenRouter's routers (auto, fusion, ...) list a zero cost but send the call to paid models
                # OpenCode's own free models need no sign-in; the others need that provider's credential.
                ready = norm(prov) in have or prov == "opencode"
                if free:
                    group = "Free models" if ready else "Free models (need a key)"
                    label = mid
                else:
                    group = f"{prov} (logged in)" if norm(prov) in have else prov
                    label = name
                models.append({"id": mid, "label": label, "group": group, "ready": ready, "free": free})
            order = {"Free models": 0, "Free models (need a key)": 1}
            models.sort(key=lambda m: (order.get(m["group"], 2), not m["ready"], m["group"], m["label"]))
            return {"models": models, "source": "cli"}
        return _cached("models:opencode", 600, go)

    def stream(self, prompt, *, cwd, mode="text", tier="fast", cancel=None, timeout=None, model=None):
        s = db.get_settings()
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as f:
            f.write(prompt)
            path = f.name
        try:
            argv = [self.exe() or "opencode", "run", "Follow the instructions in the attached file exactly.",
                    "-f", path, "--format", "json"]
            chosen = model or s.get("opencode_model")
            if chosen:
                argv += ["-m", chosen]
            if mode == "build":
                argv += ["--dir", cwd]
            parts: list[str] = []
            for line in run_stream(argv, cwd=cwd, cancel=cancel, timeout=timeout):
                try:
                    o = json.loads(ANSI.sub("", line))
                except ValueError:
                    continue
                part = o.get("part", {})
                if o.get("type") == "text" and part.get("text"):
                    parts.append(part["text"])
                    yield ("delta", part["text"])
                elif o.get("type") == "error":
                    data = (o.get("error") or {}).get("data") or {}
                    raise ProcError(str(data.get("message") or (o.get("error") or {}).get("name") or "OpenCode reported an error")[:400])
                elif o.get("type") == "tool_use":
                    st = part.get("state", {})
                    yield ("log", f"{part.get('tool', 'tool')} {st.get('input', {}).get('filePath', '')}".strip())
            yield ("final", "".join(parts))
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass


# ------------------------------------------------------------- Antigravity
AGY_MAX_PROMPT = 28000  # the prompt travels as one command-line argument; Windows allows about 32,000 characters


def _fit_prompt(prompt: str) -> str:
    """Keep a very long prompt under the command-line limit by shortening its middle (task first, rules last)."""
    if len(prompt) <= AGY_MAX_PROMPT:
        return prompt
    keep_head, keep_tail = 13000, 14000
    return (prompt[:keep_head] + "\n\n[... the middle of this prompt was shortened to fit ...]\n\n" + prompt[-keep_tail:])


@contextmanager
def agy_home():
    """A throwaway home folder for one Antigravity call.

    Antigravity loads every MCP server and plugin from the real home folder at start-up, which made each call
    take 30 to 90 seconds. A clean home with an empty MCP list answers in a few seconds, never touches the
    user's own Antigravity settings or history, and still signs in through the operating system's keyring.
    """
    base = db.DATA_DIR / "agy"
    base.mkdir(parents=True, exist_ok=True)
    for old in base.glob("home-*"):  # leftovers from a crash
        try:
            if time.time() - old.stat().st_mtime > 3600:
                shutil.rmtree(old, ignore_errors=True)
        except OSError:
            pass
    home = Path(tempfile.mkdtemp(prefix="home-", dir=base))
    cfg = home / ".gemini" / "config"
    cfg.mkdir(parents=True)
    (cfg / "mcp_config.json").write_text('{"mcpServers":{}}', encoding="utf-8")
    try:
        yield {"USERPROFILE": str(home), "HOME": str(home)}
    finally:
        for _ in range(5):  # the language server may hold files for a moment after it exits
            shutil.rmtree(home, ignore_errors=True)
            if not home.exists():
                break
            time.sleep(0.4)


class Antigravity(Provider):
    id, label, binary = "antigravity", "Antigravity", "agy"
    tiered = True

    def exe(self) -> Optional[str]:
        found = resolve_exe("agy")
        if found:
            return found
        guess = Path.home() / ".gemini" / "bin" / ("agy.exe" if os.name == "nt" else "agy")
        return str(guess) if guess.exists() else None

    def usage(self) -> dict:
        # Antigravity has no usage or quota command, but every call reports its token counts, so add those up.
        row = db.one("SELECT COALESCE(SUM(tokens_in + tokens_out), 0) AS n FROM api_usage WHERE provider='antigravity' AND at>?",
                     (time.time() - 7 * 86400,)) or {"n": 0}
        return {"confidence": "exact", "unit": "tokens", "used": float(row["n"]), "limit": None, "resets_at": None,
                "read_at": time.time(), "label": "Tokens used by 200 OK in the last 7 days"}

    def required_flags(self):
        return [self.exe() or "agy", "--help"], ["--print", "--output-format", "--model", "--mode"]

    def auth_status(self) -> dict:
        # There is no status command, so trust the last real test call. Until one has run, assume signed in.
        res = _verified.get(self.id)
        if res and not res["ok"] and re.search(r"(?i)not logged in|sign in|log in|authenticat|unauthori[sz]ed", res.get("error") or ""):
            return {"logged_in": False, "account": None, "plan": None}
        return {"logged_in": bool(self.exe()), "account": None, "plan": "Antigravity sign-in"}

    def login_command(self):
        return [self.exe() or "agy"]

    def models(self) -> dict:
        def go():
            exe = self.exe()
            if not exe:
                return {"models": [], "source": "cli"}
            with agy_home() as env:
                out = run_text([exe, "models"], timeout=60, env=env)
            models = []
            for line in out.splitlines():
                if "\t" not in line:
                    continue
                mid, label = (x.strip() for x in line.split("\t", 1))
                group = "Gemini" if label.startswith("Gemini") else "Claude" if label.startswith("Claude") else "Other models"
                models.append({"id": mid, "label": label, "group": group})
            if not models:
                return {"models": [], "source": "cli", "error": "no models listed"}
            return {"models": models, "source": "cli"}
        return _cached("models:antigravity", 600, go)

    def stream(self, prompt, *, cwd, mode="text", tier="fast", cancel=None, timeout=None, model=None):
        s = db.get_settings()
        model = model or (s["antigravity_model_strong"] if tier == "strong" else s["antigravity_model_fast"])
        argv = [self.exe() or "agy", f"--print={_fit_prompt(prompt)}", "--output-format", "stream-json",
                "--print-timeout", f"{int(timeout or 900)}s", "--disable-slash-commands",
                # Text steps may not change anything (plan mode); builds may edit files, and shell commands are
                # refused because print mode cannot ask for permission.
                "--mode", "accept-edits" if mode == "build" else "plan"]
        if model:
            argv += ["--model", model]
        final: Optional[str] = None
        notes: list[str] = []
        with agy_home() as env:
            for line in run_stream(argv, cwd=cwd, cancel=cancel, timeout=timeout, env=env):
                try:
                    o = json.loads(line)
                except ValueError:
                    if line.strip():
                        notes.append(line.strip())
                    continue
                ev = o.get("event")
                if ev == "step_update":
                    su = o.get("step_update", {})
                    if su.get("step_type") == "agent_response" and su.get("text_delta"):
                        yield ("delta", su["text_delta"])
                    elif su.get("step_type") == "tool" and su.get("state") == "ACTIVE":
                        params = (su.get("tool_info") or {}).get("parameters") or {}
                        target = next((str(v) for k, v in params.items() if str(k).lower() in ("path", "targetfile", "file", "filepath")), "")
                        yield ("log", f"{su.get('tool_name', 'tool')} {target}".strip())
                elif ev == "result":
                    res = o.get("result", {})
                    if res.get("status") not in (None, "SUCCESS"):
                        raise ProcError(str(res.get("error") or res.get("response") or res.get("status"))[:400])
                    final = res.get("response") or ""
                    u = res.get("usage") or {}
                    tin, tout = int(u.get("input_tokens") or 0), int(u.get("output_tokens") or 0) + int(u.get("thinking_tokens") or 0)
                    if tin or tout:
                        db.x("INSERT INTO api_usage(provider,tokens_in,tokens_out,at) VALUES(?,?,?,?)", ("antigravity", tin, tout, time.time()))
        if final is None:
            raise ProcError(" ".join(notes)[:400] or "Antigravity returned no answer")
        yield ("final", final.strip())


PROVIDERS: dict[str, Provider] = {p.id: p for p in (Claude(), Antigravity(), OpenCode())}


def get(pid: str) -> Provider:
    if pid not in PROVIDERS:
        raise KeyError(pid)
    return PROVIDERS[pid]


def open_login_terminal(pid: str) -> None:
    """Open the CLI's own login flow in a new terminal window. We never see credentials."""
    argv = get(pid).login_command()
    if os.name == "nt":
        subprocess.Popen(["cmd", "/c", "start", "cmd", "/k", subprocess.list2cmdline(argv)])
    else:
        subprocess.Popen(["x-terminal-emulator", "-e", *argv])
