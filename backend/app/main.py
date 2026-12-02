"""200 OK backend: FastAPI + SQLite. Binds to localhost; every call needs the launch token."""
from __future__ import annotations

import json
import os
import re
import shutil
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from . import md_sync, monitor, planshare, remote, streams
from . import apiproviders, brainstorm, build, comments, db, evidence, intel, lifecycle, pipeline, providercheck, providers, research, runs, sandbox, spec, timers
from .runner import Cancelled
from .schema import Plan

TOKEN = os.environ.get("COUNCIL_TOKEN") or "dev"
apiproviders.install()  # Ollama, OpenRouter, DeepSeek, Grok and the others join the shared provider registry


@asynccontextmanager
async def lifespan(_app: FastAPI):
    remote.startup()  # opens the signed-in account's database (db.init runs inside)
    apiproviders.install()  # now that the database exists, pick up custom providers and their settings
    lifecycle.start()
    import threading
    if not os.environ.get("COUNCIL_NO_WARMUP"):
        threading.Thread(target=providers.warm_up, daemon=True).start()
        threading.Thread(target=sandbox.cleanup_leftovers, daemon=True).start()  # containers a crash left behind
    yield


app = FastAPI(title="200 OK", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173", "null", "file://"],
    allow_methods=["*"], allow_headers=["*"],
    expose_headers=["X-Cache", "X-Data-Version"],  # the screens read these to know a reply came from memory
)


@app.middleware("http")
async def require_token(request: Request, call_next):
    if request.method == "OPTIONS" or request.url.path == "/health":
        return await call_next(request)
    if request.headers.get("authorization") != f"Bearer {TOKEN}":
        return JSONResponse({"detail": "Missing or wrong token"}, status_code=401)
    return await call_next(request)


app.include_router(remote.router)


@app.get("/health")
def health():
    return {"ok": True, "api": 2, "db": str(db.DB_PATH), "active_runs": lifecycle.active_runs()}


@app.post("/lifecycle/ping")
def lifecycle_ping():
    """The app's heartbeat. Also how a reopened app checks that this backend is the one it started."""
    return {"active_runs": lifecycle.ping()}


@app.post("/lifecycle/detach")
def lifecycle_detach():
    """The app is closing. Keep running while any step is running, then exit."""
    n = lifecycle.detach()
    return {"active_runs": n, "keeps_running": n > 0}


# ----------------------------------------------------------------- projects
class NewProject(BaseModel):
    description: str
    hours: int = 24
    provider: Optional[str] = None
    params: dict = {}


@app.post("/projects")
def create_project(body: NewProject):
    if len(body.description.strip()) < 10:
        raise HTTPException(400, "Describe the challenge in a sentence or two.")
    pid = uuid.uuid4().hex[:10]
    provider = body.provider or db.get_settings()["default_provider"]
    name = " ".join(body.description.split()[:6])
    db.x("INSERT INTO projects(id,name,description,hours,team,provider,status,params,created_at,updated_at)"
         " VALUES(?,?,?,?,?,?,?,?,?,?)",
         (pid, name, body.description.strip(), body.hours, 0, provider, "new",
          json.dumps(body.params), db.now(), db.now()))
    timers.ensure_project_timer(
        pid, body.hours,
        owner_name=str(body.params.get("owner_name") or ""),
        pin=bool(body.params.get("pin_timer")),
        start=bool(body.params.get("start_timer")),
    )
    return {"id": pid}


@app.get("/projects")
def list_projects():
    rows = db.q("SELECT id,name,status,provider,model_fast,model_strong,updated_at FROM projects"
                " ORDER BY updated_at DESC")
    for r in rows:
        a = runs.active_for(r["id"])
        r["running"] = bool(a)
        r["stage"] = a.stage if a else None
    return rows


class SessionPatch(BaseModel):
    provider: Optional[str] = None
    model_fast: Optional[str] = None
    model_strong: Optional[str] = None
    name: Optional[str] = None


@app.patch("/projects/{pid}/session")
def patch_session(pid: str, body: SessionPatch):
    """Change the provider, model or name of a session. Allowed between steps, not during one."""
    if not _exists(pid):
        raise HTTPException(404, "Session not found")
    if runs.active_for(pid):
        raise HTTPException(409, "Wait for the current step to finish before switching.")
    p = pipeline.project_row(pid)
    sent = body.model_fields_set
    sets: dict = {}
    if body.provider and body.provider != p["provider"]:
        try:
            prov = providers.get(body.provider)
        except KeyError:
            raise HTTPException(400, "Unknown provider")
        if not prov.detect()["installed"]:
            raise HTTPException(400, f"{prov.label} is not installed or not on PATH.")
        if not prov.auth_status().get("logged_in"):
            raise HTTPException(400, f"{prov.label} is not logged in. Open Settings, then Providers.")
        sets["provider"] = body.provider
        # Model names belong to one provider, so start from that provider's defaults.
        if "model_fast" not in sent and "model_strong" not in sent:
            sets["model_fast"] = None
            sets["model_strong"] = None
    for k in ("model_fast", "model_strong"):
        if k in sent:
            sets[k] = (getattr(body, k) or "").strip() or None
    if body.name is not None and body.name.strip():
        sets["name"] = body.name.strip()[:80]
        sets["name_custom"] = 1
    if sets:
        cols = ", ".join(f"{k}=?" for k in sets)
        db.x(f"UPDATE projects SET {cols}, updated_at=? WHERE id=?", (*sets.values(), db.now(), pid))
    return _state(pid)


def _decode_item(i: dict) -> dict:
    i["selected"] = bool(i.get("selected", 1))
    for k, default in (("frameworks", []), ("advantages", []), ("missing", []), ("meta", {})):
        try:
            i[k] = json.loads(i.get(k) or json.dumps(default))
        except ValueError:
            i[k] = default
    return i


def _decisions(pid: str) -> dict:
    row = db.one("SELECT data FROM council_decisions WHERE project_id=?", (pid,))
    try:
        return json.loads(row["data"]) if row else {"decisions": [], "open_questions": []}
    except ValueError:
        return {"decisions": [], "open_questions": []}


def _checks(cur, p) -> list:
    """The approval checks for the current plan, so the Approve step can show them before anything is clicked."""
    if not cur:
        return []
    try:
        return spec.validate_plan(Plan.model_validate_json(cur["plan_json"]), p["hours"])
    except Exception:  # noqa: BLE001 - a damaged plan must not break the whole session view
        return []


def _stale(pid: str, current: int) -> dict:
    """Which steps last ran on an older version of the challenge, so their results are outdated."""
    out = {}
    for st in ("research", "brainstorm", "council"):
        r = db.one("SELECT challenge_version AS v FROM runs WHERE project_id=? AND stage=? AND status='done'"
                   " ORDER BY started_at DESC LIMIT 1", (pid, st))
        out[st] = bool(r and (r["v"] or 1) < current)
    return out


def _state(pid: str) -> dict:
    try:
        p = pipeline.project_row(pid)
    except KeyError:
        raise HTTPException(404, "Project not found")
    try:
        p["params"] = json.loads(p.get("params") or "{}")
    except ValueError:
        p["params"] = {}
    cur = pipeline.latest_plan(pid)
    active = runs.active_for(pid)
    return {
        "project": p,
        "items": [_decode_item(i) for i in db.q(
            "SELECT repo,url,stars,stack,gap,summary,frameworks,advantages,missing,meta,selected FROM research_items"
            " WHERE project_id=? ORDER BY stars DESC", (pid,))],
        "notes": db.q("SELECT persona,anchor,note FROM council_notes WHERE project_id=? ORDER BY id", (pid,)),
        "plan": json.loads(cur["plan_json"]) if cur else None,
        "version": cur["version"] if cur else None,
        "versions": db.q("SELECT version,source,created_at,summary,frozen FROM plan_versions WHERE project_id=? ORDER BY version DESC", (pid,)),
        "chat": db.q("SELECT role,text FROM chat_messages WHERE project_id=? ORDER BY id", (pid,)),
        "brainstorm": {"concepts": brainstorm.list_concepts(pid), "meta": brainstorm.public_meta(pid)},
        "runs": db.q("SELECT id,stage,status,error,started_at,finished_at,challenge_version,tokens_in,tokens_out FROM runs"
                     " WHERE project_id=? ORDER BY started_at DESC LIMIT 10", (pid,)),
        "stale": _stale(pid, p.get("challenge_version") or 1),
        "checks": _checks(cur, p),
        "decisions": _decisions(pid),
        "comments": comments.list_comments(pid),
        "build": {"tasks": build.tasks_for_state(pid, p.get("approved_version")), "report": build.report_for_state(pid, p.get("approved_version"))},
        "frozen": bool(cur and db.one("SELECT frozen FROM plan_versions WHERE project_id=? AND version=?", (pid, cur["version"]))["frozen"]),
        "sources": [{"id": e["id"], "kind": e["kind"], "title": e["title"], "body": e["body"][:300]}
                    for e in evidence.items(pid, ["idea", "text"]) if e["meta"].get("origin") == "sources"],
        "active_run": {"id": active.id, "stage": active.stage} if active else None,
        "timer": timers.ensure_project_timer(pid, p.get("hours") or 24),
        "stream": streams.link_for(pid),
    }


@app.get("/projects/{pid}")
def get_project(pid: str):
    return _state(pid)


@app.delete("/projects/{pid}")
def delete_project(pid: str):
    for t in ("research_items", "council_notes", "plan_versions", "chat_messages", "runs",
              "brainstorm_concepts", "brainstorm_meta", "evidence", "challenge_history", "research_reports",
              "checkpoints", "research_dismissed", "council_decisions", "build_tasks", "build_reports", "plan_comments",
              "plan_shares", "imported_notes"):
        db.x(f"DELETE FROM {t} WHERE project_id=?", (pid,))
    db.x("DELETE FROM projects WHERE id=?", (pid,))
    return {"ok": True}


def _start(pid: str, stage: str, fn):
    p = pipeline.project_row(pid) if _exists(pid) else None
    if not p:
        raise HTTPException(404, "Project not found")
    streams.require_modifier(pid)
    if runs.active_for(pid):
        raise HTTPException(409, "Something is already running for this project.")
    prov = providers.get(p["provider"])
    info = prov.detect()
    if not info["installed"]:
        raise HTTPException(400, f"{prov.label} is not installed or not on PATH.")
    if not prov.auth_status().get("logged_in"):
        raise HTTPException(400, f"{prov.label} is not logged in. Open Settings, then Providers.")
    run = runs.start(pid, stage, prov.id, fn)
    return {"run_id": run.id}


def _exists(pid: str) -> bool:
    return db.one("SELECT 1 AS x FROM projects WHERE id=?", (pid,)) is not None


class ResearchBody(BaseModel):
    refresh: bool = False
    note_ids: list[str] = []


@app.post("/projects/{pid}/research")
def start_research(pid: str, body: ResearchBody = ResearchBody()):
    return _start(pid, "research", lambda run: pipeline.run_research(run, refresh=body.refresh, note_ids=body.note_ids))


class Selection(BaseModel):
    repos: Optional[list[str]] = None  # None means every project
    selected: bool


@app.put("/projects/{pid}/research/selection")
def set_selection(pid: str, body: Selection):
    """Choose which researched projects the council gets to see."""
    if not _exists(pid):
        raise HTTPException(404, "Project not found")
    streams.require_modifier(pid)
    if body.repos is None:
        db.x("UPDATE research_items SET selected=? WHERE project_id=?", (int(body.selected), pid))
    else:
        db.xmany([("UPDATE research_items SET selected=? WHERE project_id=? AND repo=?", (int(body.selected), pid, r))
                  for r in body.repos])
    return {"selected": db.one("SELECT COUNT(*) AS n FROM research_items WHERE project_id=? AND selected=1", (pid,))["n"],
            "total": db.one("SELECT COUNT(*) AS n FROM research_items WHERE project_id=?", (pid,))["n"]}


class BriefPatch(BaseModel):
    description: Optional[str] = None
    hours: Optional[int] = None
    params: Optional[dict] = None


@app.patch("/projects/{pid}/brief")
def edit_brief(pid: str, body: BriefPatch):
    """Edit the description and the other Describe settings at any time."""
    if not _exists(pid):
        raise HTTPException(404, "Project not found")
    streams.require_modifier(pid)
    if runs.active_for(pid):
        raise HTTPException(409, "Wait for the current step to finish before switching.")
    sets: dict = {}
    if body.description is not None:
        if len(body.description.strip()) < 10:
            raise HTTPException(400, "Describe the challenge in a sentence or two.")
        pipeline.set_challenge(pid, body.description)  # a new challenge version; the old text is kept
    if body.hours is not None:
        sets["hours"] = max(1, min(int(body.hours), 720))
    if body.params is not None:
        sets["params"] = json.dumps(body.params)
    if sets:
        cols = ", ".join(f"{k}=?" for k in sets)
        db.x(f"UPDATE projects SET {cols}, brief_updated_at=?, updated_at=? WHERE id=?",
             (*sets.values(), db.now(), db.now(), pid))
    pr = body.params if isinstance(body.params, dict) else {}
    timers.update_project_timer(
        pid,
        target_hours=float(sets["hours"]) if "hours" in sets else None,
        owner_name=str(pr["owner_name"]) if "owner_name" in pr else None,
        pin=bool(pr["pin_timer"]) if "pin_timer" in pr else None,
    )
    return _state(pid)


class AnalyseBody(BaseModel):
    repo: str


@app.post("/projects/{pid}/research/analyse")
def analyse_repo(pid: str, body: AnalyseBody):
    return _start(pid, "analyse", lambda run: pipeline.run_analyse(run, body.repo))


class CouncilBody(BaseModel):
    use_idea: bool = False
    note_ids: list[str] = []


@app.post("/projects/{pid}/council")
def start_council(pid: str, body: CouncilBody = CouncilBody()):
    return _start(pid, "council", lambda run: pipeline.run_council(run, use_idea=body.use_idea, note_ids=body.note_ids))


class BrainstormBody(BaseModel):
    ideas: str = ""
    repos: str = ""
    budget: str = "balanced"
    web: bool = True
    round2: bool = False
    note_ids: list[str] = []


@app.post("/projects/{pid}/brainstorm")
def start_brainstorm(pid: str, body: BrainstormBody):
    if not _exists(pid):
        raise HTTPException(404, "Project not found")
    if body.budget not in brainstorm.BUDGETS:
        raise HTTPException(400, "Unknown budget")
    if not body.round2:
        ideas, repos = brainstorm.parse_inputs(body.ideas, body.repos)
        added = [e for e in evidence.items(pid, ["idea", "text"]) if e["meta"].get("origin") != "brainstorm"]
        if len(ideas) + len(intel.selected_repos(pid, repos)) + len(added) < 2:
            raise HTTPException(400, "Add at least two ideas or repositories.")
        p = pipeline.project_row(pid)
        params = json.loads(p.get("params") or "{}")
        params.update(brainstorm_ideas=body.ideas, brainstorm_repos=body.repos,
                      brainstorm_budget=body.budget, brainstorm_web=body.web)
        db.x("UPDATE projects SET params=? WHERE id=?", (json.dumps(params), pid))
    elif not brainstorm.get_meta(pid).get("can_round2"):
        raise HTTPException(400, "Round 2 is not available for this brainstorm.")
    return _start(pid, "brainstorm", lambda run: brainstorm.run_brainstorm(
        run, budget=body.budget, round2=body.round2, web=body.web, note_ids=body.note_ids))


class ConceptPatch(BaseModel):
    user_notes: Optional[str] = None
    chosen: Optional[bool] = None
    status: Optional[str] = None  # candidate | selected | rejected


@app.patch("/projects/{pid}/brainstorm/concepts/{cid}")
def patch_concept(pid: str, cid: int, body: ConceptPatch):
    try:
        return {"concepts": brainstorm.set_concept(pid, cid, body.user_notes, body.chosen, body.status)}
    except KeyError:
        raise HTTPException(404, "Idea not found")
    except ValueError as e:
        raise HTTPException(400, str(e))


def _idea_call(pid: str, fn, *args):
    if not _exists(pid):
        raise HTTPException(404, "Project not found")
    if runs.active_for(pid):
        raise HTTPException(409, "Something is already running for this project.")
    try:
        return fn(pid, *args)
    except KeyError:
        raise HTTPException(404, "Idea not found")
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, runs.friendly_error(e) + " Your idea is unchanged.")


@app.post("/projects/{pid}/brainstorm/concepts/{cid}/improve")
def improve_concept(pid: str, cid: int):
    return {"concepts": _idea_call(pid, brainstorm.improve_concept, cid)}


class MergeBody(BaseModel):
    ids: list[int]


@app.post("/projects/{pid}/brainstorm/merge")
def merge_concepts(pid: str, body: MergeBody):
    return {"concepts": _idea_call(pid, brainstorm.merge_concepts, body.ids)}


@app.post("/projects/{pid}/brainstorm/concepts/{cid}/convert")
def convert_concept(pid: str, cid: int):
    """Make an idea the session's challenge. Only ever called from an explicit, confirmed button."""
    _idea_call(pid, brainstorm.convert_concept, cid)
    return _state(pid)


class SourcesBody(BaseModel):
    kind: str  # repos | search | ideas | text
    text: str


@app.post("/projects/{pid}/sources")
def add_sources(pid: str, body: SourcesBody):
    """Give the research more material: repositories, an extra search, your own ideas, a product description."""
    if not _exists(pid):
        raise HTTPException(404, "Project not found")
    text = (body.text or "").strip()
    if not text:
        raise HTTPException(400, "Write or paste something first.")
    added = 0
    if body.kind in ("repos", "search"):
        try:
            if body.kind == "repos":
                _, names = brainstorm.parse_inputs("", text)
                found = [r for r in (research.repo_info(n) for n in names[:10]) if r]
            else:
                found = research.search_repos(text[:120], per_page=8)
        except research.RateLimited as e:
            raise HTTPException(429, f"GitHub is rate limiting searches for {e.seconds} seconds")
        except Exception:  # noqa: BLE001
            raise HTTPException(502, "Could not reach GitHub. Check your internet connection, then try again.")
        have = {r["repo"].lower() for r in db.q("SELECT repo FROM research_items WHERE project_id=?", (pid,))}
        for r in found:
            if r["full_name"].lower() in have:
                continue
            meta = {k: r.get(k) for k in ("language", "topics", "forks", "pushed_at", "license", "open_issues", "description")}
            meta["analysed"] = False
            db.x("INSERT INTO research_items(project_id,repo,url,stars,stack,gap,summary,frameworks,advantages,missing,meta,selected)"
                 " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                 (pid, r["full_name"], r["url"], r["stars"], r.get("language", ""), "", r.get("description", ""),
                  "[]", "[]", "[]", json.dumps(meta), 1 if body.kind == "repos" else 0))
            db.x("DELETE FROM research_dismissed WHERE project_id=? AND repo=?", (pid, r["full_name"]))
            added += 1
    elif body.kind == "ideas":
        ideas, _ = brainstorm.parse_inputs(text, "")
        for t in ideas:
            evidence.add_idea(pid, t, "sources")
        added = len(ideas)
    elif body.kind == "text":
        evidence.add_text(pid, text[:2500])
        added = 1
    else:
        raise HTTPException(400, "Unknown source kind")
    return {"added": added, "state": _state(pid)}


@app.delete("/projects/{pid}/sources/{eid}")
def delete_source(pid: str, eid: int):
    db.x("DELETE FROM evidence WHERE id=? AND project_id=? AND kind IN ('idea','text')", (eid, pid))
    return _state(pid)


class RefineBody(BaseModel):
    notes: str


@app.post("/projects/{pid}/brainstorm/concepts/{cid}/refine")
def refine_concept(pid: str, cid: int, body: RefineBody):
    if runs.active_for(pid):
        raise HTTPException(409, "Something is already running for this project.")
    try:
        return {"concepts": brainstorm.refine_concept(pid, cid, body.notes)}
    except KeyError:
        raise HTTPException(404, "Idea not found")
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, runs.friendly_error(e) + " Your idea is unchanged.")


@app.post("/projects/{pid}/brainstorm/use")
def use_brainstorm_idea(pid: str):
    if not _exists(pid):
        raise HTTPException(404, "Project not found")
    if runs.active_for(pid):
        raise HTTPException(409, "Something is already running for this project.")
    try:
        brainstorm.use_concept(pid)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return _state(pid)


class Chat(BaseModel):
    message: str
    comment_ids: list[int] = []  # plan comments sent along with this prompt (they are resolved when the plan changes)
    note_ids: list[str] = []    # selected team stage notes sent along with this prompt


def _optimize_call(pid: str, fn, *args):
    if not _exists(pid):
        raise HTTPException(404, "Project not found")
    if runs.active_for(pid):
        raise HTTPException(409, "Something is already running for this project.")
    try:
        return fn(pid, *args)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, runs.friendly_error(e) + " Your idea is unchanged.")


@app.post("/projects/{pid}/brainstorm/optimize")
def optimize_idea(pid: str):
    return {"meta": _optimize_call(pid, brainstorm.optimize_idea)}


@app.post("/projects/{pid}/brainstorm/optimize/chat")
def optimize_chat(pid: str, body: Chat):
    return {"meta": _optimize_call(pid, brainstorm.optimize_chat, body.message)}


@app.post("/projects/{pid}/plan/chat")
def plan_chat(pid: str, body: Chat):
    if not _exists(pid):
        raise HTTPException(404, "Project not found")
    streams.require_modifier(pid)
    if runs.active_for(pid):
        raise HTTPException(409, "Something is already running for this project.")
    try:
        return pipeline.plan_chat(pid, body.message, comment_ids=body.comment_ids, note_ids=body.note_ids)
    except pipeline.PlanBusy as e:
        raise HTTPException(409, str(e))
    except Cancelled:
        raise HTTPException(409, "Stopped.")
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, runs.friendly_error(e) + " Your plan is unchanged.")


@app.post("/projects/{pid}/plan/stop")
def stop_plan_edit(pid: str):
    """Stop the plan edit that is running (a prompt or a section update). The plan is left as it was."""
    return {"stopped": pipeline.stop_plan_job(pid)}


class CommentBody(BaseModel):
    path: str = ""
    quote: str = ""
    text: str


class CommentPatch(BaseModel):
    text: Optional[str] = None
    status: Optional[str] = None


class ApplyBody(BaseModel):
    ids: Optional[list[int]] = None


@app.post("/projects/{pid}/plan/comments")
def add_comment(pid: str, body: CommentBody):
    if not _exists(pid):
        raise HTTPException(404, "Project not found")
    try:
        comments.create(pid, body.path, body.quote, body.text)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"comments": comments.list_comments(pid)}


@app.patch("/projects/{pid}/plan/comments/{cid}")
def edit_comment(pid: str, cid: int, body: CommentPatch):
    try:
        comments.update(pid, cid, body.text, body.status)
    except KeyError:
        raise HTTPException(404, "Comment not found")
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"comments": comments.list_comments(pid)}


@app.delete("/projects/{pid}/plan/comments/{cid}")
def remove_comment(pid: str, cid: int):
    comments.delete(pid, cid)
    return {"comments": comments.list_comments(pid)}


class ShareBody(BaseModel):
    workspace_id: str
    version: Optional[int] = None


def _relay(call):
    """Run a planshare call and turn its errors into HTTP errors."""
    try:
        return call()
    except KeyError:
        raise HTTPException(404, "Project not found")
    except ValueError as e:
        raise HTTPException(400, str(e))
    except remote.RemoteError as e:
        raise HTTPException(e.status, e.detail)


@app.post("/projects/{pid}/plan/share")
def share_plan(pid: str, body: ShareBody):
    """Publish a frozen copy of one plan version to a workspace so its members can read it and add notes."""
    return _relay(lambda: planshare.share(pid, body.workspace_id, body.version))


@app.get("/projects/{pid}/plan/shares")
def plan_shares(pid: str):
    if not _exists(pid):
        raise HTTPException(404, "Project not found")
    return _relay(lambda: planshare.list_shares(pid))


@app.post("/projects/{pid}/plan/shares/import-notes")
def import_team_notes(pid: str):
    """Bring the team's notes into this plan's comments (one-way: later edits on the server do not change them)."""
    out = _relay(lambda: planshare.import_notes(pid))
    return {**out, "comments": comments.list_comments(pid)}


@app.post("/projects/{pid}/plan/comments/apply")
def apply_comments(pid: str, body: ApplyBody = ApplyBody()):
    """Make the changes the open comments ask for, in one edit. Comments that were applied are resolved."""
    if not _exists(pid):
        raise HTTPException(404, "Project not found")
    if runs.active_for(pid):
        raise HTTPException(409, "Something is already running for this project.")
    try:
        return {**comments.apply(pid, body.ids), "comments": comments.list_comments(pid)}
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, runs.friendly_error(e) + " Your plan is unchanged.")


@app.get("/projects/{pid}/plan/version/{version}")
def plan_version(pid: str, version: int):
    """Read an older version without changing anything."""
    row = db.one("SELECT plan_json FROM plan_versions WHERE project_id=? AND version=?", (pid, version))
    if not row:
        raise HTTPException(404, "Version not found")
    return {"version": version, "plan": json.loads(row["plan_json"])}


@app.delete("/projects/{pid}/plan/version/{version}")
def delete_plan_version(pid: str, version: int):
    if not _exists(pid):
        raise HTTPException(404, "Project not found")
    if pipeline.project_row(pid)["status"] in ("approved", "building", "built"):
        raise HTTPException(400, "The plan is approved, so its versions are kept.")
    rows = db.q("SELECT version FROM plan_versions WHERE project_id=?", (pid,))
    if not any(r["version"] == version for r in rows):
        raise HTTPException(404, "Version not found")
    if len(rows) <= 1:
        raise HTTPException(400, "This is the only version, so it cannot be deleted.")
    db.x("DELETE FROM plan_versions WHERE project_id=? AND version=?", (pid, version))
    return {"deleted": version, "current": max(r["version"] for r in rows if r["version"] != version)}


@app.post("/projects/{pid}/plan/restore/{version}")
def restore(pid: str, version: int):
    try:
        return {"version": pipeline.restore_plan(pid, version)}
    except KeyError:
        raise HTTPException(404, "Version not found")


@app.get("/projects/{pid}/plan/diff")
def plan_diff(pid: str, a: int, b: int):
    try:
        return pipeline.plan_diff(pid, a, b)
    except KeyError:
        raise HTTPException(404, "Version not found")


class RegenBody(BaseModel):
    sections: list[str]


@app.post("/projects/{pid}/plan/regenerate")
def regenerate_plan(pid: str, body: RegenBody):
    if not _exists(pid):
        raise HTTPException(404, "Project not found")
    if runs.active_for(pid):
        raise HTTPException(409, "Something is already running for this project.")
    try:
        return pipeline.regenerate_sections(pid, body.sections)
    except pipeline.PlanBusy as e:
        raise HTTPException(409, str(e))
    except Cancelled:
        raise HTTPException(409, "Stopped.")
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, runs.friendly_error(e) + " Your plan is unchanged.")


class ApproveBody(BaseModel):
    force: bool = False


@app.post("/projects/{pid}/plan/unfreeze")
def unfreeze_plan(pid: str):
    if not _exists(pid):
        raise HTTPException(404, "Project not found")
    if runs.active_for(pid):
        raise HTTPException(409, "Something is already running for this project.")
    try:
        pipeline.unfreeze(pid)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return _state(pid)


@app.post("/projects/{pid}/approve")
def approve(pid: str, body: ApproveBody = ApproveBody()):
    if not _exists(pid):
        raise HTTPException(404, "Project not found")
    streams.require_modifier(pid)
    try:
        return pipeline.approve(pid, force=body.force)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except KeyError:
        raise HTTPException(404, "Project not found")


@app.post("/projects/{pid}/generate")
def generate(pid: str):
    return _start(pid, "generate", pipeline.run_generate)


class VerifyBody(BaseModel):
    repair: bool = False


@app.post("/projects/{pid}/build/verify")
def verify_build(pid: str, body: VerifyBody = VerifyBody()):
    """Run the sandbox checks again. With repair=true, failing parts also go to the repair agent."""
    return _start(pid, "verify", lambda run: build.run_verify(run, repair=body.repair))


@app.get("/projects/{pid}/files")
def project_files(pid: str):
    p = pipeline.project_row(pid) if _exists(pid) else None
    if not p:
        raise HTTPException(404, "Project not found")
    if not p["build_dir"] or not Path(p["build_dir"]).exists():
        return {"build_dir": p["build_dir"], "files": []}
    files = pipeline._list_files(Path(p["build_dir"]))
    return {"build_dir": p["build_dir"],
            "files": [{"path": k, "size": v} for k, v in sorted(files.items())]}


@app.get("/runs/{rid}/events")
def run_events(rid: str, after: int = 0):
    run = runs.RUNS.get(rid)
    if not run:
        row = db.one("SELECT status,error FROM runs WHERE id=?", (rid,))
        if not row:
            raise HTTPException(404, "Run not found")
        body = json.dumps({"i": 0, "type": "end", "status": row["status"], "error": row["error"]}) + "\n"
        return StreamingResponse(iter([body]), media_type="application/x-ndjson")
    return StreamingResponse(run.stream(after), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/runs/{rid}/stop")
def stop_run(rid: str):
    run = runs.RUNS.get(rid)
    if not run:
        raise HTTPException(404, "Run not found")
    run.cancel.set()
    return {"ok": True}


# ---------------------------------------------------------------- providers
def _provider_info(p: providers.Provider, refresh: bool = False) -> dict:
    if refresh:
        providers._cache.clear()
    d = p.detect()
    auth = p.auth_status() if d["installed"] else {"logged_in": False}
    if refresh and auth.get("logged_in"):
        p.verify()  # a real test call; for Claude it also refreshes the exact usage reading
    use = p.usage()
    return {"id": p.id, "label": p.label, **d, "auth": auth, "usage": use, "check": providers._verified.get(p.id),
            **p.extra()}


PROVIDERS_WAIT = 1.5  # seconds /providers waits for slow checks before answering with "checking" placeholders


def _placeholder(p: providers.Provider) -> dict:
    """A provider whose check has not finished: every field a screen reads is present, and `checking` marks it as not ready
    (the app removes these in one place, so no screen shows or selects one)."""
    return {"id": p.id, "label": p.label, "kind": getattr(p, "kind", "cli"), "checking": True, "installed": False,
            "version": None, "compatible": True, "missing_flags": [], "path": None, "auth": {"logged_in": False},
            "usage": {"confidence": "unavailable", "unit": "", "used": None, "limit": None, "resets_at": None,
                      "label": "Usage unavailable", "read_at": None},
            "check": None}


_provider_checks = providercheck.ProviderChecks(lambda p: _provider_info(p), _placeholder)  # one check per provider at a time


@app.get("/providers")
def list_providers():
    return _provider_checks.collect(list(providers.PROVIDERS.values()), PROVIDERS_WAIT)


@app.post("/providers/{pid}/refresh")
def refresh_provider(pid: str):
    try:
        info = _provider_info(providers.get(pid), refresh=True)
    except KeyError:
        raise HTTPException(404, "Unknown provider")
    _provider_checks.forget(pid)
    return info


@app.get("/providers/{pid}/models")
def provider_models(pid: str):
    try:
        return providers.get(pid).models()
    except KeyError:
        raise HTTPException(404, "Unknown provider")
    except Exception as e:  # noqa: BLE001
        return {"models": [], "source": "cli", "error": runs.friendly_error(e)}


def _api_provider(pid: str):
    p = providers.PROVIDERS.get(pid)
    if not p or getattr(p, "kind", "") != "api":
        raise HTTPException(404, "Unknown provider")
    return p


class ApiConfig(BaseModel):
    base_url: Optional[str] = None
    model_fast: Optional[str] = None
    model_strong: Optional[str] = None


@app.put("/api-providers/{pid}")
def configure_api_provider(pid: str, body: ApiConfig):
    """Change an API provider's address or its default quick and strong models."""
    _api_provider(pid)
    if body.base_url and not re.match(r"^https?://", body.base_url.strip()):
        raise HTTPException(400, "The address must start with http:// or https://")
    apiproviders.update_provider(pid, body.base_url, body.model_fast, body.model_strong)
    return _provider_info(providers.PROVIDERS[pid])


@app.put("/api-providers/{pid}/key")
def set_api_key(pid: str, body: dict = Body(...)):
    """Store (or, with an empty key, remove) the API key in the system keyring."""
    _api_provider(pid)
    if not apiproviders.set_key(pid, (body.get("key") or "").strip()):
        raise HTTPException(500, "Could not reach the system keyring.")
    providers._verified.pop(pid, None)
    for k in [k for k in providers._cache if k.endswith(f":{pid}")]:
        providers._cache.pop(k, None)
    return _provider_info(providers.PROVIDERS[pid])


class CustomProvider(BaseModel):
    label: str
    base_url: str
    needs_key: bool = True


@app.post("/api-providers")
def add_api_provider(body: CustomProvider):
    """Add any service that speaks the OpenAI-compatible chat protocol."""
    if len(body.label.strip()) < 2:
        raise HTTPException(400, "Give the provider a name.")
    if not re.match(r"^https?://", body.base_url.strip()):
        raise HTTPException(400, "The address must start with http:// or https://")
    pid = apiproviders.add_custom(body.label, body.base_url, body.needs_key)
    return _provider_info(providers.PROVIDERS[pid])


@app.delete("/api-providers/{pid}")
def remove_api_provider(pid: str):
    """Remove a custom provider. Sessions that used it go back to the default provider."""
    p = _api_provider(pid)
    if not p.custom:
        raise HTTPException(400, "Built-in providers cannot be removed. Remove their key instead.")
    fallback = db.get_settings()["default_provider"]
    if fallback == pid or fallback not in providers.PROVIDERS:
        fallback = "claude"
    db.x("UPDATE projects SET provider=?, model_fast=NULL, model_strong=NULL WHERE provider=?", (fallback, pid))
    apiproviders.remove_custom(pid)
    return {"ok": True, "moved_to": fallback}


@app.post("/providers/{pid}/login")
def login_provider(pid: str):
    try:
        providers.open_login_terminal(pid)
    except KeyError:
        raise HTTPException(404, "Unknown provider")
    return {"ok": True}


# ----------------------------------------------------------------- settings
@app.get("/settings")
def get_settings():
    return {**db.get_settings(), "has_github_token": bool(research.get_token())}


@app.put("/settings")
def put_settings(values: dict = Body(...)):
    return db.set_settings(values)


@app.get("/projects/{pid}/folder-stats")
def get_project_folder_stats(pid: str):
    return monitor.scan_project_folder(pid)


@app.post("/projects/{pid}/recommend")
def post_project_recommend(pid: str, payload: dict = Body(default={})):
    try:
        return monitor.recommend_next_steps(pid, payload)
    except ValueError as e:
        raise HTTPException(404, str(e))
    except Exception as e:
        raise HTTPException(502, str(e))


@app.put("/settings/github-token")
def put_token(body: dict = Body(...)):
    ok = research.set_token((body.get("token") or "").strip())
    if not ok:
        raise HTTPException(500, "Could not reach the system keyring.")
    return {"has_github_token": bool(research.get_token())}


@app.get("/sandbox/status")
def sandbox_status():
    return {**sandbox.status(), "pull": sandbox.PULL}


class PrepareBody(BaseModel):
    kinds: list[str] = ["node", "python"]


@app.post("/sandbox/prepare")
def sandbox_prepare(body: PrepareBody = PrepareBody()):
    """Download the sandbox base images. The app only calls this after the user confirms the download."""
    try:
        started = sandbox.start_pull(body.kinds)
    except sandbox.SandboxUnavailable as e:
        raise HTTPException(400, str(e))
    return {"started": started, "pull": sandbox.PULL}


@app.get("/diagnostics")
def diagnostics():
    provs = []
    for p in providers.PROVIDERS.values():
        d = p.detect()
        provs.append({"id": p.id, "label": p.label, **d})
    return {"providers": provs, "github": research.rate_status(),
            "backend": {"db": str(db.DB_PATH), "ok": True}}


@app.get("/data/info")
def data_info():
    size = db.DB_PATH.stat().st_size if db.DB_PATH.exists() else 0
    n = lambda t: db.one(f"SELECT COUNT(*) AS n FROM {t}")["n"]  # noqa: E731
    return {"db": str(db.DB_PATH), "size": size, "projects": n("projects"),
            "plan_versions": n("plan_versions"), "cache_rows": n("research_cache") + n("http_cache")}


@app.get("/data/export")
def data_export():
    out = []
    for p in db.q("SELECT * FROM projects"):
        st = _state(p["id"])
        out.append(st)
    return {"projects": out}


@app.post("/data/clear-cache")
def clear_cache():
    db.x("DELETE FROM research_cache")
    db.x("DELETE FROM http_cache")
    return {"ok": True}


@app.delete("/data/projects")
def delete_all(confirm: bool = False):
    if not confirm:
        raise HTTPException(400, "Confirm to delete all projects.")
    for t in ("research_items", "council_notes", "plan_versions", "chat_messages", "runs",
              "brainstorm_concepts", "brainstorm_meta", "evidence", "challenge_history", "research_reports",
              "checkpoints", "research_dismissed", "council_decisions", "build_tasks", "build_reports", "plan_comments",
              "plan_shares", "imported_notes", "project_timers", "projects"):
        db.x(f"DELETE FROM {t}")
    return {"ok": True}


# ----------------------------------------------------------------- timers & dashboard
class HackathonTimerBody(BaseModel):
    title: Optional[str] = None
    total_hours: Optional[float] = None
    action: Optional[str] = None


class ProjectTimerBody(BaseModel):
    action: Optional[str] = None
    owner_name: Optional[str] = None
    target_hours: Optional[float] = None
    pin: Optional[bool] = None


class ColleagueTimerBody(BaseModel):
    member_id: str
    project_id: str
    room: str = ""
    owner_name: str
    project_name: str
    target_seconds: int = 0
    elapsed_seconds: float = 0
    started_at: Optional[float] = None
    status: str = "idle"
    stage: str = "new"
    progress_pct: int = 0


@app.get("/timers")
def get_timers():
    d = timers.dashboard_state()
    return {"hackathon": d["hackathon"], "pinned": d["pinned"]}


@app.put("/timers/hackathon")
def put_hackathon_timer(body: HackathonTimerBody):
    return {"hackathon": timers.update_hackathon_timer(title=body.title, total_hours=body.total_hours, action=body.action)}


@app.post("/projects/{pid}/timer")
def post_project_timer(pid: str, body: ProjectTimerBody):
    if not _exists(pid):
        raise HTTPException(404, "Project not found")
    return {"timer": timers.update_project_timer(pid, action=body.action, owner_name=body.owner_name,
                                                 target_hours=body.target_hours, pin=body.pin)}


@app.post("/timers/colleagues")
def post_colleague_timer(body: ColleagueTimerBody):
    timers.upsert_colleague_timer(body.model_dump())
    return {"ok": True}


@app.get("/dashboard")
def get_dashboard():
    return timers.dashboard_state()


# ----------------------------------------------------------------- shared streams & modifier governance
class StreamPromoteBody(BaseModel):
    workspace_id: str


class StreamPushBody(BaseModel):
    stage: str = "update"
    summary: str = ""


class StreamPullBody(BaseModel):
    stream_id: Optional[str] = None


class StreamModifierBody(BaseModel):
    modifier_user_id: str


class StreamRoleBody(BaseModel):
    user_id: str
    role: str


class StageNoteCreateBody(BaseModel):
    stage: str
    target_ref: str = ""
    text: str


@app.get("/projects/{pid}/stream")
def get_project_stream(pid: str):
    if not _exists(pid):
        raise HTTPException(404, "Project not found")
    return _relay(lambda: streams.get_stream_state(pid))


@app.post("/projects/{pid}/stream/promote")
def promote_project_stream(pid: str, body: StreamPromoteBody):
    if not _exists(pid):
        raise HTTPException(404, "Project not found")
    return _relay(lambda: streams.promote(pid, body.workspace_id))


@app.post("/projects/{pid}/stream/push")
def push_project_stream(pid: str, body: StreamPushBody = StreamPushBody()):
    if not _exists(pid):
        raise HTTPException(404, "Project not found")
    return _relay(lambda: streams.push(pid, body.stage, body.summary))


@app.post("/projects/{pid}/stream/pull")
def pull_project_stream(pid: str, body: StreamPullBody = StreamPullBody()):
    if not _exists(pid):
        raise HTTPException(404, "Project not found")
    st = _relay(lambda: streams.pull(pid, body.stream_id))
    return {"stream": st, "state": _state(pid)}


@app.post("/projects/{pid}/stream/modifier")
def set_project_modifier(pid: str, body: StreamModifierBody):
    if not _exists(pid):
        raise HTTPException(404, "Project not found")
    return _relay(lambda: streams.handoff_modifier(pid, body.modifier_user_id))


@app.put("/projects/{pid}/stream/roles")
def set_project_role(pid: str, body: StreamRoleBody):
    if not _exists(pid):
        raise HTTPException(404, "Project not found")
    lk = streams.link_for(pid)
    if not lk:
        raise HTTPException(400, "Project is not shared to a team stream")
    return _relay(lambda: streams._ok(remote.request("PUT", f"/team/streams/{lk['stream_id']}/roles",
                                                     json_body={"user_id": body.user_id, "role": body.role})))


@app.post("/projects/{pid}/stream/notes")
def add_project_stage_note(pid: str, body: StageNoteCreateBody):
    if not _exists(pid):
        raise HTTPException(404, "Project not found")
    return _relay(lambda: streams.send_stage_note(pid, body.stage, body.target_ref, body.text))


@app.get("/projects/{pid}/stream/diff")
def diff_project_stream(pid: str, from_ver: int, to_ver: int):
    lk = streams.link_for(pid)
    if not lk:
        raise HTTPException(400, "Project is not shared to a team stream")
    return _relay(lambda: streams._ok(remote.request("GET", f"/team/streams/{lk['stream_id']}/diff?from_ver={from_ver}&to_ver={to_ver}")))


@app.post("/projects/{pid}/stream/rollback")
def rollback_project_stream(pid: str, target_version: int):
    lk = streams.link_for(pid)
    if not lk:
        raise HTTPException(400, "Project is not shared to a team stream")
    streams.require_modifier(pid)
    _relay(lambda: streams._ok(remote.request("POST", f"/team/streams/{lk['stream_id']}/rollback?target_version={target_version}")))
    st = _relay(lambda: streams.pull(pid, lk["stream_id"]))
    return {"stream": st, "state": _state(pid)}


class MdShareBody(BaseModel):
    workspace_id: str
    agent_name: str = "council"


class MdPushBody(BaseModel):
    agent_name: str = "agent"
    summary: str = "Updated plan"


@app.post("/projects/{pid}/md/share")
def share_project_md(pid: str, body: MdShareBody):
    if not _exists(pid):
        raise HTTPException(404, "Project not found")
    return _relay(lambda: md_sync.share_md(pid, body.workspace_id, body.agent_name))


@app.post("/projects/{pid}/md/pull")
def pull_project_md(pid: str, doc_id: Optional[str] = None):
    if not _exists(pid):
        raise HTTPException(404, "Project not found")
    return _relay(lambda: md_sync.pull_md(pid, doc_id))


@app.post("/projects/{pid}/md/push")
def push_project_md(pid: str, body: MdPushBody = MdPushBody()):
    if not _exists(pid):
        raise HTTPException(404, "Project not found")
    return _relay(lambda: md_sync.push_md(pid, body.agent_name, body.summary))
