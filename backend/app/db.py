"""SQLite storage (stdlib sqlite3, WAL mode)."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Optional

DATA_DIR = Path(os.environ.get("COUNCIL_DATA") or (Path.home() / "Council"))
DB_PATH = DATA_DIR / "council.db"
# Each signed-in account has its own database and projects folder under DATA_DIR/accounts/<user id>/, so sessions,
# plans and chat belong to the account. Without an account the original shared database is used.
LEGACY_PATH = DB_PATH
ACTIVE_DIR = DATA_DIR
_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects(
  id TEXT PRIMARY KEY, name TEXT, description TEXT, hours INTEGER, team INTEGER,
  provider TEXT, status TEXT, draft TEXT, build_dir TEXT, approved_version INTEGER,
  created_at REAL, updated_at REAL);
CREATE TABLE IF NOT EXISTS runs(
  id TEXT PRIMARY KEY, project_id TEXT, stage TEXT, provider TEXT, status TEXT,
  error TEXT, started_at REAL, finished_at REAL);
CREATE TABLE IF NOT EXISTS research_items(
  id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT, repo TEXT, url TEXT,
  stars INTEGER, stack TEXT, gap TEXT, summary TEXT);
CREATE TABLE IF NOT EXISTS council_notes(
  id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT, persona TEXT, anchor TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS plan_versions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT, version INTEGER,
  plan_json TEXT, patch_json TEXT, source TEXT, created_at REAL);
CREATE TABLE IF NOT EXISTS chat_messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT, role TEXT, text TEXT, created_at REAL);
CREATE TABLE IF NOT EXISTS usage_readings(
  id INTEGER PRIMARY KEY AUTOINCREMENT, provider TEXT, used REAL, lim REAL, unit TEXT,
  confidence TEXT, resets_at REAL, detail TEXT, read_at REAL);
CREATE TABLE IF NOT EXISTS research_cache(key TEXT PRIMARY KEY, payload TEXT, created_at REAL);
CREATE TABLE IF NOT EXISTS http_cache(url TEXT PRIMARY KEY, etag TEXT, body TEXT, fetched_at REAL);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS research_dismissed(project_id TEXT, repo TEXT, PRIMARY KEY(project_id, repo));
CREATE TABLE IF NOT EXISTS api_usage(id INTEGER PRIMARY KEY AUTOINCREMENT, provider TEXT, tokens_in INTEGER, tokens_out INTEGER, at REAL);
CREATE TABLE IF NOT EXISTS brainstorm_concepts(
  id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT, rnd INTEGER, rank INTEGER, score REAL,
  chosen INTEGER DEFAULT 0, user_notes TEXT DEFAULT '', data TEXT);
CREATE TABLE IF NOT EXISTS brainstorm_meta(project_id TEXT PRIMARY KEY, data TEXT);
CREATE TABLE IF NOT EXISTS build_tasks(
  project_id TEXT, approved_version INTEGER, task_id TEXT, title TEXT, kind TEXT, files TEXT, depends_on TEXT,
  status TEXT, attempts INTEGER DEFAULT 0, summary TEXT, position INTEGER,
  PRIMARY KEY(project_id, approved_version, task_id));
CREATE TABLE IF NOT EXISTS build_reports(
  project_id TEXT, approved_version INTEGER, data TEXT, created_at REAL, PRIMARY KEY(project_id, approved_version));
CREATE TABLE IF NOT EXISTS plan_comments(
  id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT, version INTEGER, path TEXT, section TEXT, quote TEXT, text TEXT,
  status TEXT DEFAULT 'open', created_at REAL, resolved_version INTEGER);
CREATE TABLE IF NOT EXISTS plan_shares(
  project_id TEXT, version INTEGER, shared_id TEXT, workspace_id TEXT, shared_at REAL, PRIMARY KEY(project_id, shared_id));
CREATE TABLE IF NOT EXISTS imported_notes(note_id TEXT PRIMARY KEY, project_id TEXT, imported_at REAL);
CREATE TABLE IF NOT EXISTS council_decisions(project_id TEXT PRIMARY KEY, challenge_version INTEGER, data TEXT);
CREATE TABLE IF NOT EXISTS evidence(
  id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT, kind TEXT, ref TEXT, title TEXT, body TEXT, meta TEXT,
  challenge_version INTEGER, fetched_at REAL);
CREATE UNIQUE INDEX IF NOT EXISTS evidence_ref ON evidence(project_id, kind, ref);
CREATE TABLE IF NOT EXISTS challenge_history(
  project_id TEXT, version INTEGER, description TEXT, created_at REAL, PRIMARY KEY(project_id, version));
CREATE TABLE IF NOT EXISTS research_reports(
  project_id TEXT PRIMARY KEY, challenge_version INTEGER, sig TEXT, data TEXT, created_at REAL);
CREATE TABLE IF NOT EXISTS checkpoints(
  project_id TEXT, key TEXT, challenge_version INTEGER, data TEXT, created_at REAL, PRIMARY KEY(project_id, key));
CREATE TABLE IF NOT EXISTS project_timers(
  project_id TEXT PRIMARY KEY, owner_name TEXT DEFAULT '', target_seconds INTEGER DEFAULT 86400,
  elapsed_seconds REAL DEFAULT 0, started_at REAL, status TEXT DEFAULT 'idle',
  pinned INTEGER DEFAULT 0, updated_at REAL);
CREATE TABLE IF NOT EXISTS colleague_timers(
  member_id TEXT, project_id TEXT, room TEXT DEFAULT '', owner_name TEXT, project_name TEXT,
  target_seconds INTEGER DEFAULT 0, elapsed_seconds REAL DEFAULT 0, started_at REAL,
  status TEXT DEFAULT 'idle', stage TEXT DEFAULT 'new', progress_pct INTEGER DEFAULT 0,
  updated_at REAL, PRIMARY KEY(member_id, project_id));
"""

DEFAULTS: dict[str, Any] = {
    "default_provider": "claude",
    "language": "en",
    "claude_model_fast": "haiku",
    "claude_model_strong": "sonnet",
    "opencode_model": "opencode/deepseek-v4.1-flash-free",
    "antigravity_model_fast": "gemini-3.8-flash-low",
    "antigravity_model_strong": "gemini-3.8-flash-high",
    "max_queries": 5,
    "use_cache": True,
    "web_fallback": False,
    "personas": {"Product Reviewer": True, "Technical Reviewer": True, "Market Reviewer": True, "Risk Reviewer": True,
                 "UX Reviewer": True, "Judge": False},
    "persona_timeout": 90,
    "structure_preset": "strict",  # BigBang project structure rules: strict | prototype | library
    "sandbox_enabled": True,  # run install, lint and tests of generated code in Docker
    "sandbox_memory": "2g",
    "sandbox_cpus": 2,
    "build_repair_attempts": 3,
    # which model tier each kind of agent uses: "fast" (cheap) or "strong"
    "agent_tiers": {"research": "fast", "problem": "fast", "opportunity": "strong", "strategy": "strong",
                    "evaluate": "fast", "chief": "strong", "merge": "strong", "synthesis": "strong", "spec": "strong",
                    "tasks": "strong", "repair": "strong"},
    "synth_tier": "strong",
    "token_saver": True,
    "projects_root": str(DATA_DIR / "projects"),
    "build_timeout_min": 20,
    "stop_on_escape": True,
    "keep_versions_days": 30,
    "onboarding_done": False,
    "profile_pseudo": "",
    "profile_avatar": "",
    "engineering_field": "",
    "preferred_stack": [],
    "project_types": [],
    "notifications_enabled": True,
    "hackathon_timer": {"title": "Hackathon", "total_hours": 48, "ends_at": None, "status": "idle", "paused_remaining": None},
    "display_name": "",
    "team_room": "",
    "sync_url": "",
    "widget_colors": {
        "general": {"bg": "#111827", "accent": "#2fd3c6", "text": "#f8fafc"},
        "projects": {},
    },
}


def conn() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    return c  # WAL is a property of the database file, set once in init()


# Columns added after the first release. Existing databases are upgraded in place.
MIGRATIONS = {
    "projects": [("params", "TEXT"), ("model_fast", "TEXT"), ("model_strong", "TEXT"), ("brief_updated_at", "REAL"), ("name_custom", "INTEGER DEFAULT 0"),
                 ("challenge_version", "INTEGER DEFAULT 1"), ("stream_id", "TEXT"), ("synced_version", "INTEGER DEFAULT 0"),
                 ("md_doc_id", "TEXT"), ("md_version", "INTEGER DEFAULT 0")],
    "runs": [("challenge_version", "INTEGER"), ("tokens_in", "INTEGER DEFAULT 0"), ("tokens_out", "INTEGER DEFAULT 0")],
    "council_notes": [("challenge_version", "INTEGER")],
    "plan_versions": [("challenge_version", "INTEGER"), ("frozen", "INTEGER DEFAULT 0"), ("spec_hash", "TEXT"),
                      ("summary", "TEXT"), ("forced", "INTEGER DEFAULT 0")],
    "brainstorm_concepts": [("status", "TEXT DEFAULT 'candidate'"), ("parents", "TEXT"), ("challenge_version", "INTEGER")],
    "research_items": [("frameworks", "TEXT"), ("advantages", "TEXT"), ("missing", "TEXT"), ("meta", "TEXT"),
                       ("selected", "INTEGER DEFAULT 1")],
}


def init() -> None:
    c = conn()
    c.execute("PRAGMA journal_mode=WAL")
    c.executescript(SCHEMA)
    for table, cols in MIGRATIONS.items():
        have = {r["name"] for r in c.execute(f"PRAGMA table_info({table})").fetchall()}
        for name, typ in cols:
            if name not in have:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {name} {typ}")
    # The Gemini CLI provider was removed (Google no longer accepts its login). Sessions that used it move to
    # Antigravity, Google's replacement; model names belong to a provider, so those start from the defaults.
    c.execute("UPDATE projects SET provider='antigravity', model_fast=NULL, model_strong=NULL WHERE provider='gemini'")
    c.execute("DELETE FROM settings WHERE key='gemini_model' OR (key='default_provider' AND value='\"gemini\"')")
    c.commit()
    c.close()
    try:  # a Gemini API key saved by an earlier version is no longer used
        import keyring
        keyring.delete_password("council", "gemini")
    except Exception:
        pass


def use_account(user_id: Optional[str]) -> None:
    """Point the app at an account's database (created on first use), or at the shared one for None.
    Callers must make sure no step is running: a running step keeps writing to whichever database is active."""
    global DB_PATH, ACTIVE_DIR
    if user_id:
        if not _UUID.match(user_id):
            raise ValueError("Invalid account id")
        ACTIVE_DIR = DATA_DIR / "accounts" / user_id.lower()
        ACTIVE_DIR.mkdir(parents=True, exist_ok=True)
        DB_PATH = ACTIVE_DIR / "council.db"
    else:
        ACTIVE_DIR = DATA_DIR
        DB_PATH = LEGACY_PATH
    init()


def legacy_info() -> dict:
    """Sessions saved before accounts existed, offered for a one-time import into an account that has none yet."""
    out = {"available": False, "projects": 0}
    if DB_PATH == LEGACY_PATH or not LEGACY_PATH.exists():
        return out
    try:
        c = sqlite3.connect(f"file:{LEGACY_PATH.as_posix()}?mode=ro", uri=True, timeout=10)
        try:
            n = c.execute("SELECT COUNT(*) FROM projects").fetchone()[0]
        finally:
            c.close()
    except sqlite3.Error:
        return out
    mine = (one("SELECT COUNT(*) AS n FROM projects") or {"n": 0})["n"]
    return {"available": n > 0 and mine == 0, "projects": n}


def import_legacy() -> int:
    """Copy the earlier sessions into the (empty) active account. The original database is left untouched."""
    info = legacy_info()
    if not info["available"]:
        raise ValueError("There is nothing to import, or this account already has sessions.")
    c = conn()
    try:
        c.execute("PRAGMA foreign_keys=OFF")
        c.execute("ATTACH DATABASE ? AS old", (str(LEGACY_PATH),))  # only read from
        tables = [r["name"] for r in c.execute("SELECT name FROM main.sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        old_tables = {r["name"] for r in c.execute("SELECT name FROM old.sqlite_master WHERE type='table'")}
        for t in tables:
            if t == "settings" or t not in old_tables:
                continue  # the account keeps its own settings
            mine = [r["name"] for r in c.execute(f"PRAGMA main.table_info({t})")]
            theirs = {r["name"] for r in c.execute(f"PRAGMA old.table_info({t})")}
            cols = ", ".join(f'"{k}"' for k in mine if k in theirs)
            c.execute(f'INSERT INTO main."{t}" ({cols}) SELECT {cols} FROM old."{t}"')
        c.commit()
        c.execute("DETACH DATABASE old")
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()
    return info["projects"]


def q(sql: str, params: tuple = ()) -> list[dict]:
    c = conn()
    try:
        return [dict(r) for r in c.execute(sql, params).fetchall()]
    finally:
        c.close()


def one(sql: str, params: tuple = ()) -> Optional[dict]:
    rows = q(sql, params)
    return rows[0] if rows else None


def x(sql: str, params: tuple = ()) -> int:
    c = conn()
    try:
        cur = c.execute(sql, params)
        c.commit()
        return cur.lastrowid or 0
    finally:
        c.close()


def xmany(statements: list[tuple[str, tuple]]) -> None:
    c = conn()
    try:
        for sql, params in statements:
            c.execute(sql, params)
        c.commit()
    finally:
        c.close()


def get_settings() -> dict:
    out = dict(DEFAULTS)
    out["projects_root"] = str(ACTIVE_DIR / "projects")  # each account builds into its own folder by default
    for r in q("SELECT key,value FROM settings"):
        try:
            out[r["key"]] = json.loads(r["value"])
        except ValueError:
            pass
    # Reviewers added in later versions show up (switched on) even when personas were saved earlier.
    if isinstance(out.get("personas"), dict):  # only the reviewers that exist today, newer ones switched on
        out["personas"] = {k: out["personas"].get(k, v) for k, v in DEFAULTS["personas"].items()}
    if isinstance(out.get("agent_tiers"), dict):
        out["agent_tiers"] = {**DEFAULTS["agent_tiers"], **out["agent_tiers"]}
    return out


def set_settings(values: dict) -> dict:
    stmts = []
    for k, v in values.items():
        if k == "language" and v not in ("en", "fr", "ar"):
            continue  # only the three supported languages are accepted
        if k == "structure_preset" and v not in ("strict", "prototype", "library"):
            continue
        if k in DEFAULTS:
            stmts.append(("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (k, json.dumps(v))))
    if stmts:
        xmany(stmts)
    return get_settings()


def now() -> float:
    return time.time()
