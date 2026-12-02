"""Pipeline stages: research, council, plan chat, generate."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Optional, Type, TypeVar

import jsonpatch
from pydantic import BaseModel

from . import db, providers, research
from .runner import Cancelled
from .runs import Run
from . import spec, structure
from .schema import (Synthesis, ChatReply, LLMJsonError, Notes, Plan, Queries, Summaries,
                     parse_model, slugify)

T = TypeVar("T", bound=BaseModel)

PERSONAS = {
    "Product Reviewer": "You judge user value and scope: who the product is for, the single sharpest wedge, and what to cut.",
    "Technical Reviewer": "You judge architecture and feasibility: the simplest design a small team can finish and demo in the time.",
    "Market Reviewer": "You judge competitors and differentiation: where to win, where not to compete, and who pays or benefits.",
    "Risk Reviewer": "You judge what can go wrong: security, privacy, complexity, dependencies, and the demo breaking on stage.",
    "UX Reviewer": "You judge the user journey: the first 30 seconds, what is confusing, and the one screen that must look great.",
    "Judge": "You are a hackathon judge. You say what would make the demo memorable and what would lose points.",
}

LANG_NAMES = {"en": "English", "fr": "French", "ar": "Arabic"}


def lang_name() -> str:
    """The language chosen in the app. The AI writes its answers in it."""
    return LANG_NAMES.get(db.get_settings().get("language", "en"), "English")


def _lang_rule() -> str:
    code = db.get_settings().get("language", "en")
    rule = (f"LANGUAGE: Write every human-readable text value in {LANG_NAMES.get(code, 'English')}, "
            "whatever language the input is in. Keep JSON keys, fixed values (such as must, should, could), "
            "code, file paths, URLs and the names of libraries and products exactly as they are.")
    if code == "ar":
        rule += " Use Modern Standard Arabic, and keep the JSON valid with straight double quotes."
    return rule


PLAN_SHAPE = """{
  "name": "short product name",
  "pitch": "one sentence: the problem and the product",
  "target_user": "who it is for",
  "objectives": ["measurable objective"],
  "requirements": {
    "functional": [{"id": "FR1", "text": "...", "priority": "must|should|could"}],
    "non_functional": [{"id": "NFR1", "text": "performance, security or usability requirement"}]
  },
  "stories": [{"id": "US1", "as_a": "...", "i_want": "...", "so_that": "...", "acceptance": ["testable criterion"]}],
  "features": [{"title": "...", "priority": "must|should|could", "why": "..."}],
  "differentiators": ["..."],
  "architecture": {"summary": "how the parts fit together", "components": ["..."]},
  "stack": {"frontend": "...", "backend": "...", "data": "...", "ai": "..."},
  "database": [{"table": "...", "fields": ["name: type"], "notes": "..."}],
  "api": [{"method": "GET", "path": "/...", "purpose": "...", "request": "...", "response": "..."}],
  "milestones": [{"title": "...", "hours": 2}],
  "testing": {"strategy": "how it will be tested", "cases": ["..."]},
  "constraints": ["..."],
  "risks": ["..."],
  "file_tree": [{"path": "relative/path.ext", "purpose": "..."}]
}"""


# ------------------------------------------------------------------ helpers
def project_row(pid: str) -> dict:
    p = db.one("SELECT * FROM projects WHERE id=?", (pid,))
    if not p:
        raise KeyError(pid)
    return p


def latest_plan(pid: str) -> Optional[dict]:
    row = db.one("SELECT * FROM plan_versions WHERE project_id=? ORDER BY version DESC LIMIT 1", (pid,))
    return row


def add_plan_version(pid: str, plan: Plan, source: str, patch: Optional[list] = None, summary: str = "") -> int:
    cur = latest_plan(pid)
    version = (cur["version"] if cur else 0) + 1
    db.x("INSERT INTO plan_versions(project_id,version,plan_json,patch_json,source,created_at,challenge_version,summary)"
         " VALUES(?,?,?,?,?,?,?,?)",
         (pid, version, plan.model_dump_json(), json.dumps(patch or []), source, db.now(),
          project_row(pid).get("challenge_version") or 1, summary[:300]))
    # A name the user chose is kept; otherwise the session follows the plan's product name.
    db.x("UPDATE projects SET name=CASE WHEN COALESCE(name_custom,0)=1 THEN name ELSE ? END, updated_at=? WHERE id=?",
         (plan.name, db.now(), pid))
    return version


def ask(run: Optional[Run], label: str, provider: providers.Provider, prompt: str, *, cwd: str,
        tier: str = "fast", model: Optional[Type[T]] = None, timeout: float = 150,
        project: Optional[dict] = None, localise: bool = True) -> T | str:
    """Call the provider. If `model` is given, parse JSON with one retry on bad output."""
    cancel = run.cancel if run else None
    if localise:
        prompt = prompt + "\n\n" + _lang_rule()
    if model is None and db.get_settings().get("token_saver"):
        prompt = prompt + "\nKeep output concise (max 150 words, bullet points only)."

    def call(p: str) -> str:
        text = ""
        last_tick = 0.0
        chars = 0
        for kind, *rest in provider.stream(p, cwd=cwd, mode="text", tier=tier, cancel=cancel,
                                           timeout=timeout, model=_model_for(project, provider, tier)):
            if kind == "delta":
                chars += len(rest[0])
                if run and time.time() - last_tick > 0.6:
                    run.emit("tick", who=label, chars=chars)
                    last_tick = time.time()
            elif kind == "final":
                text = rest[0]
        if run:
            run.add_tokens(len(p) // 4, len(text) // 4)
        return text

    text = call(prompt)
    if model is None:
        return text
    try:
        return parse_model(model, text)
    except LLMJsonError as err:
        if run:
            run.emit("log", text=f"{label}: reply was not valid, asking once more")
        retry = (prompt + "\n\nYour previous reply could not be used: " + str(err) +
                 "\nReply again with ONLY the corrected JSON object, nothing else.")
        return parse_model(model, call(retry))


_ECO_FAST_AGENTS = {"research", "problem", "opportunity", "strategy", "evaluate", "chief", "merge", "synthesis", "tasks"}


def tier_for(agent: str) -> str:
    """The model tier chosen in Settings for this kind of agent ("fast" or "strong")."""
    s = db.get_settings()
    if s.get("token_saver") and agent in _ECO_FAST_AGENTS:
        return "fast"
    t = s.get("agent_tiers", {}).get(agent, "fast")
    return t if t in ("fast", "strong") else "fast"


def set_challenge(pid: str, text: str) -> int:
    """Change the challenge text. Every change is a new version; the old text is kept in challenge_history."""
    cur = project_row(pid)
    ver = cur.get("challenge_version") or 1
    text = text.strip()
    if text == cur["description"]:
        return ver
    db.x("INSERT OR IGNORE INTO challenge_history(project_id,version,description,created_at) VALUES(?,?,?,?)",
         (pid, ver, cur["description"], db.now()))
    ver += 1
    db.x("INSERT OR REPLACE INTO challenge_history(project_id,version,description,created_at) VALUES(?,?,?,?)",
         (pid, ver, text, db.now()))
    db.x("UPDATE projects SET description=?, challenge_version=?, brief_updated_at=?, updated_at=? WHERE id=?",
         (text, ver, db.now(), db.now(), pid))
    return ver


def _provider_for(project: dict) -> providers.Provider:
    return providers.get(project.get("provider") or db.get_settings()["default_provider"])


def _model_for(project: Optional[dict], prov: providers.Provider, tier: str) -> Optional[str]:
    """The model chosen for this session, or None to use the Settings default."""
    if not project:
        return None
    if getattr(prov, "tiered", False):  # providers with a quick model and a strong model
        return (project.get("model_strong") if tier == "strong" else project.get("model_fast")) or None
    return project.get("model_strong") or project.get("model_fast") or None


def _scratch() -> str:
    d = db.DATA_DIR / "scratch"
    d.mkdir(parents=True, exist_ok=True)
    return str(d)


# ----------------------------------------------------------------- research
def run_research(run: Run, refresh: bool = False, note_ids: Optional[list[str]] = None) -> None:
    """Find similar projects. Projects the user selected are kept; the rest are replaced by new ones."""
    project = project_row(run.project_id)
    s = db.get_settings()
    prov = _provider_for(project)
    desc = project["description"]
    max_q = int(s["max_queries"])
    if s.get("token_saver"):
        max_q = min(max_q, 2)
    team_notes = _team_notes_block(run.project_id, "research", note_ids)
    run.emit("stage", stage="research", text="Thinking of searches")

    current = db.q("SELECT repo, selected FROM research_items WHERE project_id=?", (run.project_id,))
    # Never show again what is already listed, or what the user dropped in an earlier round.
    exclude = {r["repo"].lower() for r in current} | {
        r["repo"].lower() for r in db.q("SELECT repo FROM research_dismissed WHERE project_id=?", (run.project_id,))}

    key = hashlib.sha256(f"v2|{desc}|{max_q}|{prov.id}".encode()).hexdigest()
    if s["use_cache"] and not refresh and not current and not team_notes:
        hit = db.one("SELECT payload FROM research_cache WHERE key=?", (key,))
        if hit:
            items = json.loads(hit["payload"])
            _store_items(run.project_id, items)
            run.emit("log", text="Reused saved research for this description")
            run.emit("items", items=items)
            return

    queries = ask(run, "Search ideas", prov,
                  f"""A hackathon team wants to build this:\n\n{desc}\n{_brief_text(project)}{team_notes}{_found_hint(current, exclude)}
Suggest {max_q} short GitHub search queries (2 to 4 keywords each) that would find existing
projects similar to this idea. Write the queries in English, even if the idea is not.
Reply with ONLY JSON: {{"queries": ["...", "..."]}}""",
                  cwd=_scratch(), model=Queries, project=project, localise=False).queries[:max_q]
    run.emit("queries", queries=queries)

    repos: dict[str, dict] = {}
    paused = None
    failed = 0

    # The searches do not depend on each other, so they run together. Results are merged in query order,
    # which keeps the list identical to a one-by-one run. A rate limit stops the merge, as before.
    def search(qy: str):
        if run.cancel.is_set():
            return ("cancelled", None)
        try:
            return ("ok", research.search_repos(qy))
        except research.RateLimited as e:
            return ("limited", e)
        except Exception as e:  # noqa: BLE001
            return ("error", e)

    with ThreadPoolExecutor(max_workers=max(1, min(len(queries), 5))) as ex:
        futs = [(qy, ex.submit(search, qy)) for qy in queries]
        for qy, fut in futs:
            if run.cancel.is_set():
                raise Cancelled("stopped")
            run.emit("stage", stage="research", text=f"Searching GitHub for “{qy}”")
            kind, val = fut.result()
            if kind == "limited":
                paused = val.seconds
                run.emit("rate_limited", seconds=val.seconds)
                break
            if kind == "error":
                failed += 1
                run.emit("log", text=f"Search failed for “{qy}”: {str(val)[:120]}")
            elif kind == "ok":
                for r in val:
                    repos.setdefault(r["full_name"], r)
    if run.cancel.is_set():
        raise Cancelled("stopped")
    if queries and failed == len(queries):
        # Every search failed, which is a connection problem and not "no results".
        run.emit("net_error", text="Could not reach GitHub. Check your internet connection, then research again.")
    ranked = sorted((r for r in repos.values() if r["full_name"].lower() not in exclude),
                    key=lambda r: r["stars"], reverse=True)[:8]
    # Show the repositories in the left panel straight away; the analysis fills in afterwards.
    run.emit("repos", repos=[{**_meta(r), "full_name": r["full_name"], "url": r["url"], "stars": r["stars"]}
                             for r in ranked])

    run.emit("stage", stage="research", text="Reading each project's README and dependency files")
    # Every project's dependency files and README are fetched at the same time.
    limited: list[int] = []

    def fetch(r: dict) -> None:
        if run.cancel.is_set():
            return
        r["manifests"] = research.fetch_manifests(r["full_name"])  # not API-limited
        r["readme"] = ""
        if paused:
            return
        try:
            r["readme"] = research.readme_excerpt(r["full_name"], 3500)
        except research.RateLimited as e:
            limited.append(e.seconds)

    if ranked:
        with ThreadPoolExecutor(max_workers=min(len(ranked), 8)) as ex:
            list(ex.map(fetch, ranked))
    if run.cancel.is_set():
        raise Cancelled("stopped")
    if limited:
        paused = paused or max(limited)
        run.emit("rate_limited", seconds=max(limited))
    if not ranked:
        if current:
            run.emit("log", text="No new projects were found, so your list is unchanged.")
            return
        run.emit("log", text="GitHub returned no similar projects. Planning from your description alone.")
        _store_items(run.project_id, [])
        run.emit("items", items=[])
        return

    run.emit("stage", stage="research", text="Analysing frameworks, strengths and gaps for each project")
    by_name = _analyse(run, prov, project, ranked)
    missed = [r for r in ranked if r["full_name"].lower() not in by_name]
    if missed and not run.cancel.is_set():  # the model sometimes skips one: ask again for just those
        run.emit("log", text=f"Retrying {len(missed)} project(s) the first pass skipped")
        by_name.update(_analyse(run, prov, project, missed))
    items = []
    for r in ranked:
        sm = by_name.get(r["full_name"].lower())
        deps = [d for lst in r.get("manifests", {}).values() for d in lst][:40]
        items.append({"repo": r["full_name"], "url": r["url"], "stars": r["stars"],
                      "stack": (sm.stack if sm else r["language"]) or r["language"],
                      "summary": sm.summary if sm else r["description"],
                      "gap": sm.gap if sm else "",
                      "frameworks": [f.model_dump() for f in sm.frameworks] if sm else [],
                      "advantages": sm.advantages if sm else [],
                      "missing": sm.missing if sm else [],
                      "meta": {**_meta(r), "deps": deps, "analysed": bool(sm)}})
    _store_items(run.project_id, items)
    if note_ids:
        from . import streams
        streams.mark_notes_applied(run.project_id, note_ids)
    if s["use_cache"] and not paused and not current and not team_notes and all(i["meta"]["analysed"] for i in items):
        db.x("INSERT OR REPLACE INTO research_cache(key,payload,created_at) VALUES(?,?,?)",
             (key, json.dumps(items), db.now()))
    run.emit("items", items=items)


def _evidence(r: dict) -> str:
    deps = "\n".join(f"  {f}: {', '.join(d[:25])}" for f, d in r.get("manifests", {}).items()) or "  (no manifest found)"
    return (f"REPO {r['full_name']} (stars {r['stars']}, forks {r['forks']}, language {r['language']}, "
            f"last push {(r.get('pushed_at') or '')[:10]}, topics {', '.join(r['topics'])})\n"
            f"Description: {r['description']}\nDependencies by file:\n{deps}\n"
            f"README excerpt:\n{r.get('readme', '')[:1500]}")


def _analyse(run: Run, prov: providers.Provider, project: dict, repos: list[dict]) -> dict:
    """Ask the model about repositories in small batches, in parallel. Returns {repo name lowercase: RepoSummary}."""
    desc = project["description"]

    def batch(chunk: list[dict]) -> list:
        try:
            summ = ask(run, "Analysis", prov,
                       f"""The team's idea:\n{desc}\n{_brief_text(project)}\n\nExisting GitHub projects:\n\n"""
                       + "\n\n".join(_evidence(r) for r in chunk) +
                       """\n
For EACH repo above write:
- "stack": main technologies, 6 words max
- "summary": one sentence on what it does
- "frameworks": 3 to 6 objects {"name": "...", "usage": "one short sentence on how THIS project uses it"}.
  Use only frameworks and libraries that appear in the dependency list or README. Do not invent any.
  If the evidence shows none, use an empty list.
- "advantages": 2 to 3 short strings on what this project does well or does better than the team's idea
- "missing": 2 to 4 short strings on what this project lacks compared with the team's idea and brief
- "gap": one sentence on the best opportunity this leaves the team
Include one entry for every repo listed, even when the evidence is thin. Reply with ONLY JSON:
{"items": [{"repo": "owner/name", "stack": "...", "summary": "...", "frameworks": [{"name": "...", "usage": "..."}],
 "advantages": ["..."], "missing": ["..."], "gap": "..."}]}""",
                       cwd=_scratch(), tier=tier_for("research"), model=Summaries, timeout=240, project=project)
            return summ.items
        except Cancelled:
            raise
        except Exception as e:  # noqa: BLE001
            run.emit("log", text=f"Could not analyse {len(chunk)} project(s): {str(e)[:140]}")
            return []

    chunks = [repos[i:i + 4] for i in range(0, len(repos), 4)]
    out: dict = {}
    with ThreadPoolExecutor(max_workers=2) as ex:
        for res in ex.map(batch, chunks):
            for i in res:
                out[i.repo.lower()] = i
    return out


def run_analyse(run: Run, repo: str) -> None:
    """Analyse one project again (the button shown when a project has no analysis)."""
    project = project_row(run.project_id)
    prov = _provider_for(project)
    row = db.one("SELECT * FROM research_items WHERE project_id=? AND repo=?", (run.project_id, repo))
    if not row:
        raise ValueError("That project is not in this session's research.")
    meta = json.loads(row.get("meta") or "{}")
    r = {"full_name": repo, "url": row["url"], "stars": row["stars"], "language": meta.get("language", ""),
         "topics": meta.get("topics", []), "forks": meta.get("forks", 0), "pushed_at": meta.get("pushed_at", ""),
         "description": meta.get("description", "")}
    run.emit("stage", stage="analyse", text=f"Reading {repo}")
    r["manifests"] = research.fetch_manifests(repo)
    try:
        r["readme"] = research.readme_excerpt(repo, 3500)
    except research.RateLimited as e:
        run.emit("rate_limited", seconds=e.seconds)
        r["readme"] = ""
    run.emit("stage", stage="analyse", text=f"Analysing {repo}")
    sm = _analyse(run, prov, project, [r]).get(repo.lower())
    if not sm:
        raise ValueError("The model did not return an analysis for this project. Try again, or switch the model in the bar above.")
    deps = [d for lst in r["manifests"].values() for d in lst][:40]
    db.x("UPDATE research_items SET stack=?,summary=?,gap=?,frameworks=?,advantages=?,missing=?,meta=? WHERE id=?",
         (sm.stack or row["stack"], sm.summary or row["summary"], sm.gap, json.dumps([f.model_dump() for f in sm.frameworks]),
          json.dumps(sm.advantages), json.dumps(sm.missing), json.dumps({**meta, "deps": deps, "analysed": True}), row["id"]))
    run.emit("analysed", repo=repo)


def _meta(r: dict) -> dict:
    return {"language": r.get("language", ""), "topics": r.get("topics", []), "forks": r.get("forks", 0),
            "pushed_at": r.get("pushed_at", ""), "license": r.get("license", ""),
            "open_issues": r.get("open_issues", 0), "description": r.get("description", "")}


def _brief_text(project: dict) -> str:
    """The extra parameters from the Describe step, as plain text for prompts."""
    p = json.loads(project.get("params") or "{}")
    labels = [("requirements", "Project requirements"), ("goals", "Project goals"),
              ("track", "Hackathon track or theme"), ("platform", "Target platform"),
              ("skills", "Team strengths"), ("stack_pref", "Preferred or required technology"),
              ("judging", "Judging focus"), ("level", "Experience level"), ("constraints", "Constraints")]
    lines = []
    for k, label in labels:
        v = p.get(k)
        if isinstance(v, list):
            v = ", ".join(v)
        if v:
            lines.append(f"- {label}: {v}")
    return ("The team's brief:\n" + "\n".join(lines)) if lines else ""


def _team_notes_block(pid: str, stage: str, note_ids: Optional[list[str]] = None) -> str:
    """Format selected teammate notes for the given pipeline stage into prompt instructions."""
    if not note_ids:
        return ""
    from . import streams
    rows = streams.fetch_stage_notes(pid, stage, note_ids)
    if not rows:
        return ""
    lines = []
    for r in rows:
        role = f"[{r['author_role']} · " if r.get("author_role") else "["
        who = (r.get("author") or "teammate").split("@")[0]
        tgt = f" (on {r['target_ref']})" if r.get("target_ref") else ""
        lines.append(f"- {role}{who}]{tgt}: {r['text']}")
    return "\nTeam notes for this step (address these explicitly):\n" + "\n".join(lines) + "\n"


def _found_hint(current: list[dict], exclude: set) -> str:
    if not current and not exclude:
        return ""
    names = ", ".join(sorted({r["repo"] for r in current})[:12])
    return ("\nProjects already found (look for different ones, from other angles and with other keywords): "
            + (names or "none listed"))


def _store_items(pid: str, items: list[dict]) -> None:
    """Add newly found projects to the session.

    Selected projects stay exactly as they are. Unselected ones are dropped (and remembered, so they do not
    come back). New projects start selected only when nothing was kept, so a first search selects everything
    and a later search offers its finds for the user to pick.
    """
    rows = db.q("SELECT repo, selected FROM research_items WHERE project_id=?", (pid,))
    kept = any(r["selected"] for r in rows)
    stmts = [("INSERT OR IGNORE INTO research_dismissed(project_id,repo) VALUES(?,?)", (pid, r["repo"]))
             for r in rows if not r["selected"]]
    stmts.append(("DELETE FROM research_items WHERE project_id=? AND selected=0", (pid,)))
    for i in items:
        stmts.append(("INSERT INTO research_items(project_id,repo,url,stars,stack,gap,summary,frameworks,advantages,missing,meta,selected)"
                      " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                      (pid, i["repo"], i.get("url", ""), i.get("stars", 0), i.get("stack", ""),
                       i.get("gap", ""), i.get("summary", ""), json.dumps(i.get("frameworks", [])),
                       json.dumps(i.get("advantages", [])), json.dumps(i.get("missing", [])),
                       json.dumps(i.get("meta", {})), 0 if kept else 1)))
    stmts.append(("UPDATE projects SET status='researched', updated_at=? WHERE id=?", (db.now(), pid)))
    db.xmany(stmts)


# ------------------------------------------------------------------ council
def _research_blob(pid: str) -> str:
    total = db.one("SELECT COUNT(*) AS n FROM research_items WHERE project_id=?", (pid,))["n"]
    rows = db.q("SELECT * FROM research_items WHERE project_id=? AND selected=1 ORDER BY stars DESC", (pid,))
    if not rows:
        return "(the team chose not to use any existing project as a reference)" if total else "(no similar projects were found)"
    out = []
    for r in rows:
        fw = ", ".join(f["name"] for f in json.loads(r.get("frameworks") or "[]"))
        miss = "; ".join(json.loads(r.get("missing") or "[]"))
        out.append(f"- {r['repo']} ({r['stars']} stars, {r['stack']}; frameworks: {fw or 'unknown'}): "
                   f"{r['summary']} MISSING: {miss or 'n/a'}. OPPORTUNITY: {r['gap']}")
    return "\n".join(out)


def _fit_anchor(anchor: str, draft: str) -> str:
    """Make sure the anchor is an exact substring of the draft (the UI highlights it)."""
    if anchor and anchor in draft:
        return anchor
    low = draft.lower()
    if anchor and anchor.lower() in low:
        i = low.index(anchor.lower())
        return draft[i:i + len(anchor)]
    words = set(re.findall(r"\w+", anchor.lower()))
    best, score = "", 0
    for sent in re.split(r"(?<=[.!?])\s+|\n", draft):
        sc = len(words & set(re.findall(r"\w+", sent.lower())))
        if sc > score:
            best, score = sent, sc
    return best or draft[:80]


def run_council(run: Run, use_idea: bool = False, note_ids: Optional[list[str]] = None) -> None:
    project = project_row(run.project_id)
    s = db.get_settings()
    prov = _provider_for(project)
    desc, hours = project["description"], project["hours"]
    brief = _brief_text(project)
    team_notes = _team_notes_block(run.project_id, "council", note_ids)
    research_text = _research_blob(run.project_id)
    scratch = _scratch()
    direction = ""
    if use_idea:
        from . import brainstorm
        d = brainstorm.direction_text(run.project_id)
        if d:
            direction = ("\nDirection chosen by the team (focus the draft on it, the challenge above stays the same):\n"
                         + d + "\n")

    run.emit("stage", stage="council", text="Writing a first draft")
    draft = ask(run, "Draft", prov,
                f"""A team has {hours} hours at a hackathon. Their challenge:\n{desc}\n{brief}{team_notes}\n{direction}
Existing projects found:\n{research_text}\n
Write a concept draft in Markdown, at most 150 words, straight to the point. Use exactly these four
sections, each a "## " heading followed by 2 or 3 bullets ("- ") of at most 15 words:
## What it is
## Who it is for
## How it works
## Demo
No intro, no filler, no bold or other inline formatting, no extra headings. Use concrete phrases,
because reviewers will quote them. Reply with only the draft.""",
                cwd=scratch, tier=("fast" if s.get("token_saver") else s["synth_tier"]), timeout=150, project=project)
    draft = str(draft).strip()
    db.x("UPDATE projects SET draft=?, updated_at=? WHERE id=?", (draft, db.now(), run.project_id))
    db.x("DELETE FROM council_notes WHERE project_id=?", (run.project_id,))
    run.emit("draft", text=draft)

    enabled = [n for n, on in s["personas"].items() if on and n in PERSONAS]
    if s.get("token_saver") and len(enabled) > 2:
        enabled = enabled[:2]
    run.emit("stage", stage="council", text=f"{len(enabled)} reviewers are reading the draft")
    all_notes: list[dict] = []

    def review(name: str) -> tuple[str, list[dict]]:
        res = ask(run, name, prov,
                  f"""You are the {name} on a hackathon review council. {PERSONAS[name]}
The team has {hours} hours.\n{brief}\n\nTHE DRAFT:\n{draft}\n\nEXISTING PROJECTS:\n{research_text}\n
Give 2 or 3 notes. Each note has an "anchor": an EXACT quote of 3 to 10 words copied from THE DRAFT
(from one line only, without the leading "- " or "#"),
and a "note": at most 35 words of plain, specific advice. Reply with ONLY JSON:
{{"notes": [{{"anchor": "exact words from the draft", "note": "..."}}]}}""",
                  cwd=scratch, tier="fast", model=Notes, timeout=float(s["persona_timeout"]), project=project)
        return name, [{"persona": name, "anchor": _fit_anchor(n.anchor, draft), "note": n.note}
                      for n in res.notes[:3]]

    with ThreadPoolExecutor(max_workers=max(1, min(len(enabled), 7))) as ex:
        futs = {ex.submit(review, n): n for n in enabled}
        for fut in as_completed(futs):
            name = futs[fut]
            try:
                _, notes = fut.result()
            except Cancelled:
                raise
            except Exception as e:  # noqa: BLE001
                run.emit("note_error", persona=name, error=str(e)[:200])
                continue
            for n in notes:
                db.x("INSERT INTO council_notes(project_id,persona,anchor,note,challenge_version) VALUES(?,?,?,?,?)",
                     (run.project_id, n["persona"], n["anchor"], n["note"], project.get("challenge_version") or 1))
                all_notes.append(n)
                run.emit("note", **n)
    if run.cancel.is_set():
        raise Cancelled("stopped")

    notes_text = "\n".join(f"[N{i + 1}] {n['persona']} on “{n['anchor']}”: {n['note']}" for i, n in enumerate(all_notes)) or "(none)"

    # Synthesis: the reviewers will not all agree. This agent decides, and says why.
    decisions: dict = {"decisions": [], "open_questions": []}
    if all_notes:
        run.emit("stage", stage="council", text="Resolving the reviewers' conflicts")
        try:
            syn = ask(run, "Synthesis", prov,
                      f"""You are the Synthesis Agent. The reviewers below annotated a draft and may disagree (for example one
wants more scope, another less). Group their notes by topic and decide what the plan will do about each topic.
{hours} hours. {brief}\n\nDRAFT:\n{draft}\n\nREVIEWER NOTES:\n{notes_text}\n
Give at most 8 decisions, each with a "topic", "note_ids" (the numbers N.. it settles), a "decision" (one sentence,
what the plan will do) and a "rationale" (one short sentence, naming the trade-off when notes conflicted). Also list
up to 3 "open_questions" the team still has to answer.
Reply with ONLY JSON: {{"decisions": [{{"topic": "...", "note_ids": [1, 2], "decision": "...", "rationale": "..."}}],
"open_questions": ["..."]}}""",
                      cwd=scratch, tier=tier_for("synthesis"), model=Synthesis, timeout=180, project=project)
            decisions = syn.model_dump()
            db.x("INSERT OR REPLACE INTO council_decisions(project_id,challenge_version,data) VALUES(?,?,?)",
                 (run.project_id, project.get("challenge_version") or 1, json.dumps(decisions)))
            run.emit("decisions", **decisions)
        except Cancelled:
            raise
        except Exception as e:  # noqa: BLE001 - the specification can still be written from the notes alone
            run.emit("note_error", persona="Synthesis", error=str(e)[:200])
    if run.cancel.is_set():
        raise Cancelled("stopped")
    decisions_text = "\n".join(f"- {d['topic']}: {d['decision']} ({d['rationale']})" for d in decisions["decisions"]) or "(none)"
    questions_text = "; ".join(decisions["open_questions"]) or "(none)"

    run.emit("stage", stage="council", text="Writing the specification")
    plan = ask(run, "Specification", prov,
               f"""Write the project specification for a small team. {hours} hours. {brief}{team_notes}\nKeep the scope small enough to finish.

CHALLENGE:\n{desc}\n{direction}
DRAFT:\n{draft}\n\nDECISIONS OF THE REVIEW COUNCIL:\n{decisions_text}\nOPEN QUESTIONS: {questions_text}\n
EXISTING PROJECTS:\n{research_text}\n
Rules: follow the decisions; 3 to 6 features; requirement ids are FR1, FR2, ... and NFR1, ...; story ids are US1, ...;
every user story has at least one testable acceptance criterion; "database" only when the stack stores data and "api" only
when it has a backend (otherwise empty lists); milestone hours add up to at most {hours}; file_tree lists 6 to 14 real files
for a small runnable MVP (relative paths); the testing strategy names the test tools that fit the stack.

{structure.prompt_block(preset=s["structure_preset"])}

Reply with ONLY a JSON object of exactly this shape:\n{PLAN_SHAPE}""",
               cwd=scratch, tier=tier_for("spec"), model=Plan, timeout=300, project=project)
    plan = _apply_structure(run, prov, project, s, scratch, plan)
    version = add_plan_version(run.project_id, plan, "council")
    if note_ids:
        from . import streams
        streams.mark_notes_applied(run.project_id, note_ids, version)
    db.x("DELETE FROM chat_messages WHERE project_id=?", (run.project_id,))
    db.x("UPDATE projects SET status='planned' WHERE id=?", (run.project_id,))
    run.emit("plan", version=version, plan=json.loads(plan.model_dump_json()))


def _apply_structure(run: Run, prov, project: dict, s: dict, scratch: str, plan: Plan) -> Plan:
    """Record which structure rules the plan follows, and tidy its file tree once if it breaks them."""
    plan.structure = structure.for_plan(plan, s["structure_preset"])
    problems = structure.validate_structure([f.path for f in plan.file_tree], plan.structure)
    if not problems:
        return plan
    run.emit("stage", stage="council", text="Tidying the project structure")
    listing = "\n- ".join(problems)
    tree = json.dumps([f.model_dump() for f in plan.file_tree], indent=1)
    try:
        fixed = ask(run, "Structure fixer", prov,
                    f"""The file tree of this project breaks the project structure rules. Rewrite ONLY the file_tree so it follows them
and still covers the same features. Keep the paths relative and keep 6 to 14 real files.

{structure.prompt_block(plan.structure)}

PROBLEMS:\n- {listing}

CURRENT FILE TREE:\n{tree}
Reply with ONLY JSON: {{"file_tree": [{{"path": "relative/path.ext", "purpose": "..."}}]}}""",
                    cwd=scratch, tier=tier_for("spec"), model=_section_model(["file_tree"]), timeout=180, project=project)
        plan.file_tree = fixed.file_tree
    except Cancelled:
        raise
    except Exception as e:  # noqa: BLE001 - keep the first tree; the approval check says what is wrong
        run.emit("log", text=f"Could not tidy the file tree ({str(e)[:80]})")
    return plan


# ---------------------------------------------------------------- plan chat
class PlanBusy(Exception):
    """A plan edit is already running for this session."""


_JOBS: dict[str, Run] = {}


@contextlib.contextmanager
def plan_job(pid: str, provider_id: str):
    """One plan edit at a time per session, and one that can be stopped: Stop sets the run's cancel flag, which kills the CLI."""
    if pid in _JOBS:
        raise PlanBusy("Something is already running for this project.")
    run = Run(pid, "plan", provider_id)
    _JOBS[pid] = run
    try:
        yield run
    finally:
        _JOBS.pop(pid, None)


def stop_plan_job(pid: str) -> bool:
    run = _JOBS.get(pid)
    if run:
        run.cancel.set()
    return bool(run)


def plan_chat(pid: str, message: str, *, source: str = "chat", shown: Optional[str] = None,
              comment_ids: Optional[list[int]] = None, note_ids: Optional[list[str]] = None) -> dict:
    """Change the plan as the message asks (and as the pinned comments say). Can be stopped with stop_plan_job."""
    project = project_row(pid)
    with plan_job(pid, project.get("provider") or "") as run:
        return _plan_chat(run, project, message, source, shown, comment_ids or [], note_ids or [])


def _comment_details(pid: str, ids: list[int]) -> tuple[str, list[int]]:
    """Where each attached comment is pinned, for the model. The comment text itself is already in the user's message."""
    from . import comments
    rows = [c for c in comments.list_comments(pid) if c["status"] == "open" and c["id"] in ids]
    lines = []
    for i, c in enumerate(rows, 1):
        quote = f' Selected text: "{c["quote"]}".' if c["quote"] else ""
        lines.append(f'{i}. Section: {spec.SECTIONS.get(c["section"], c["section"] or "plan")}. Location: {c["path"] or "the whole section"}.{quote}')
    head = "\n\nTHE REQUEST ABOVE INCLUDES COMMENTS PINNED TO THE PLAN. Where each one applies:\n"
    return (head + "\n".join(lines) if lines else ""), [c["id"] for c in rows]


def _plan_chat(run: Run, project: dict, message: str, source: str, shown: Optional[str], comment_ids: list[int],
               note_ids: Optional[list[str]] = None) -> dict:
    pid = project["id"]
    if project["status"] in ("approved", "building", "built"):
        raise ValueError("The plan is approved. Create a new version to change it.")
    cur = latest_plan(pid)
    if not cur:
        raise ValueError("There is no plan yet. Run the council first.")
    prov = _provider_for(project)
    old = json.loads(cur["plan_json"])
    details, attached = _comment_details(pid, comment_ids) if comment_ids else ("", [])
    team_notes = _team_notes_block(pid, "plan", note_ids)
    prompt = f"""You edit a hackathon build plan. Apply the user's request to the plan and keep everything else.
Keep milestone hours within {project['hours']} total. {_brief_text(project)} Do not add more than 8 features.

CURRENT PLAN:\n{json.dumps(old, indent=1)}\n\nUSER REQUEST:\n{message}{details}{team_notes}\n
{structure.prompt_block(preset=(old.get("structure") or {}).get("preset") or None)}
Make every change the user asks for inside "plan" itself (features, stack, milestones, risks, file_tree). Only what
is in "plan" counts, so the reply must describe only changes you really made there. If something cannot be done,
say so in the reply and leave that part of the plan as it is.
Reply with ONLY JSON: {{"reply": "one or two sentences saying what you changed", "plan": <the COMPLETE revised plan,
same shape as the current plan>}}"""
    def edit(p: str) -> tuple[ChatReply, list]:
        r = ask(run, "Plan chat", prov, p, cwd=_scratch(), tier=db.get_settings()["synth_tier"], model=ChatReply, timeout=180, project=project)
        if (old.get("structure") or {}).get("preset"):  # plans from before structure rules stay as they are
            r.plan.structure = structure.for_plan(r.plan, old["structure"]["preset"])
        return r, jsonpatch.make_patch(old, json.loads(r.plan.model_dump_json())).patch

    res, patch = edit(prompt)
    if not patch and not run.cancel.is_set():
        # The plan came back exactly as it was. A request nearly always means a change, so ask once more, firmly.
        res, patch = edit(prompt + "\n\nYour plan was identical to the current plan, so nothing changed. Apply the request inside \"plan\" now. "
                          "Only if it truly cannot be done, keep the plan as it is and say why in the reply.")
    new = json.loads(res.plan.model_dump_json())
    db.x("INSERT INTO chat_messages(project_id,role,text,created_at) VALUES(?,?,?,?)",
         (pid, "user", shown or message, db.now()))
    db.x("INSERT INTO chat_messages(project_id,role,text,created_at) VALUES(?,?,?,?)",
         (pid, "assistant", res.reply, db.now()))
    version = cur["version"]
    if patch:
        version = add_plan_version(pid, res.plan, source, patch, summary=res.reply)
    changed = spec.sections_for_paths([op["path"] for op in patch])
    if patch and attached:  # the comments sent with this request are done once the plan really changed
        db.x(f"UPDATE plan_comments SET status='resolved', resolved_version=? WHERE id IN ({','.join('?' * len(attached))})", (version, *attached))
    if patch and note_ids:
        from . import streams
        streams.mark_notes_applied(pid, note_ids, version)
    return {"reply": res.reply, "patch": patch, "version": version, "changed": bool(patch),
            "plan": new, "changed_sections": changed, "affected": spec.affected_sections(changed),
            "resolved": attached if patch else []}


def _section_model(fields: list[str]):
    """A model holding just these fields of the plan, so one section can be rewritten on its own."""
    from pydantic import Field, create_model
    defs = {}
    for f in fields:
        info = Plan.model_fields[f]
        defs[f] = (info.annotation, Field(default_factory=info.default_factory) if info.default_factory else Field(default=info.default))
    return create_model("PlanSection", **defs)


def regenerate_sections(pid: str, sections: list[str]) -> dict:
    """Rewrite only the named sections of the plan (one small call each), leaving everything else as it is. Can be stopped."""
    project = project_row(pid)
    with plan_job(pid, project.get("provider") or "") as run:
        return _regenerate_sections(run, project, sections)


def _regenerate_sections(run: Run, project: dict, sections: list[str]) -> dict:
    pid = project["id"]
    if project["status"] in ("approved", "building", "built"):
        raise ValueError("The plan is approved. Create a new version to change it.")
    cur = latest_plan(pid)
    if not cur:
        raise ValueError("There is no plan yet. Run the council first.")
    unknown = [s for s in sections if s not in spec.SECTIONS]
    if unknown or not sections:
        raise ValueError("Unknown section.")
    prov = _provider_for(project)
    old = json.loads(cur["plan_json"])
    new = json.loads(cur["plan_json"])
    for sec in [s for s in spec.SECTIONS if s in sections]:  # dependency order: each one sees the ones before it
        fields = spec.SECTION_FIELDS[sec]
        if run.cancel.is_set():
            raise Cancelled("stopped")
        res = ask(run, f"Regenerate {sec}", prov,
                  f"""You keep a hackathon project specification consistent. One section is out of date after a change.
Rewrite ONLY the section "{spec.SECTIONS[sec]}" so it matches the rest of the plan. Keep ids (FR1, US1, ...) stable
for items that still exist, and add new ids after the last one. {_brief_text(project)}
Milestone hours must add up to at most {project['hours']}. Mention nothing that the rest of the plan does not support.
{structure.prompt_block(structure.for_plan(Plan.model_validate(new))) if sec in ("file_tree", "architecture", "testing") else ""}

CURRENT PLAN:\n{json.dumps(new, indent=1)}\n
Reply with ONLY a JSON object with exactly these keys: {', '.join(fields)}.""",
                  cwd=_scratch(), tier=tier_for("spec"), model=_section_model(fields), timeout=180, project=project)
        for f in fields:
            new[f] = json.loads(res.model_dump_json())[f]
    plan = Plan.model_validate(new)
    if (old.get("structure") or {}).get("preset"):
        plan.structure = structure.for_plan(plan, old["structure"]["preset"])
    new = json.loads(plan.model_dump_json())
    patch = jsonpatch.make_patch(old, new).patch
    version = cur["version"]
    label = ", ".join(name for key, name in spec.SECTIONS.items() if key in sections)
    if patch:
        version = add_plan_version(pid, plan, "regen", patch, summary=f"Updated: {label}")
    return {"version": version, "patch": patch, "plan": new, "changed": bool(patch)}


def plan_diff(pid: str, a: int, b: int) -> dict:
    """What changed between two versions, with readable labels and the sections it touches."""
    rows = {v: db.one("SELECT plan_json FROM plan_versions WHERE project_id=? AND version=?", (pid, v)) for v in (a, b)}
    if not all(rows.values()):
        raise KeyError("version")
    old, new = (json.loads(rows[v]["plan_json"]) for v in (a, b))
    patch = jsonpatch.make_patch(old, new).patch
    out = []
    for op in patch:
        parts = [p for p in op["path"].split("/") if p]
        try:
            before = jsonpatch.JsonPointer(op["path"]).resolve(old) if op["op"] != "add" else None
        except Exception:  # noqa: BLE001
            before = None
        label = " > ".join(str(int(p) + 1) if p.isdigit() else p.replace("_", " ") for p in parts)
        out.append({"op": op["op"], "path": op["path"], "label": label, "section": (spec.sections_for_paths([op["path"]]) or [""])[0],
                    "old": before, "new": op.get("value")})
    changed = spec.sections_for_paths([op["path"] for op in patch])
    return {"from": a, "to": b, "changes": out, "sections": changed, "affected": spec.affected_sections(changed)}


def restore_plan(pid: str, version: int) -> int:
    row = db.one("SELECT plan_json FROM plan_versions WHERE project_id=? AND version=?", (pid, version))
    if not row:
        raise KeyError("version")
    plan = Plan.model_validate_json(row["plan_json"])
    return add_plan_version(pid, plan, f"restored v{version}")


# ----------------------------------------------------------------- approve
def approve(pid: str, force: bool = False) -> dict:
    project = project_row(pid)
    cur = latest_plan(pid)
    if not cur:
        raise ValueError("There is no plan to approve.")
    if project["build_dir"] and project["status"] in ("approved", "building", "built"):
        return {"build_dir": project["build_dir"], "version": project["approved_version"]}
    plan = Plan.model_validate_json(cur["plan_json"])
    checks = spec.validate_plan(plan, project["hours"])
    blocking, warnings = spec.failed(checks)
    if blocking:
        raise spec.SpecError("The plan is missing required parts: " + ", ".join(c["label"] for c in blocking) + ".", checks, True)
    if warnings and not force:
        raise spec.SpecError("The plan has gaps: " + ", ".join(c["label"] for c in warnings) + ". Approve anyway to continue.", checks, False)
    root = Path(db.get_settings()["projects_root"])
    root.mkdir(parents=True, exist_ok=True)
    # The first approval keeps the plain folder name. Later versions get their own folder, so nothing is overwritten.
    suffix = f"-v{cur['version']}" if project.get("approved_version") else ""
    target = root / f"{slugify(plan.name)}-{pid[:6]}{suffix}"
    if target.exists() and any(target.iterdir()):
        raise ValueError(f"{target} already has files. 200 OK only builds in empty folders.")
    target.mkdir(parents=True, exist_ok=True)
    db.x("UPDATE plan_versions SET frozen=1, spec_hash=?, forced=? WHERE project_id=? AND version=?",
         (spec.spec_hash(cur["plan_json"]), int(bool(warnings)), pid, cur["version"]))
    db.x("UPDATE projects SET status='approved', build_dir=?, approved_version=?, updated_at=? WHERE id=?",
         (str(target), cur["version"], db.now(), pid))
    return {"build_dir": str(target), "version": cur["version"]}


def unfreeze(pid: str) -> int:
    """Start a new editable version of an approved plan. The approved version stays frozen and its build is kept."""
    project = project_row(pid)
    if project["status"] not in ("approved", "built"):
        raise ValueError("Only an approved plan needs a new version.")
    cur = latest_plan(pid)
    plan = Plan.model_validate_json(cur["plan_json"])
    version = add_plan_version(pid, plan, "new version", [])
    db.x("UPDATE projects SET status='planned', build_dir=NULL, updated_at=? WHERE id=?", (db.now(), pid))
    return version


# ---------------------------------------------------------------- generate
def _list_files(root: Path) -> dict[str, int]:
    out = {}
    for dirpath, _dirs, files in os.walk(root):
        for f in files:
            full = Path(dirpath) / f
            try:
                out[str(full.relative_to(root)).replace("\\", "/")] = full.stat().st_size
            except OSError:
                pass
    return out


def run_generate(run: Run) -> None:
    """Build the approved plan: task graph, one build call per task, sandbox checks, repairs, README (see build.py)."""
    from . import build
    build.run_build(run)


def _emit_new(run: Run, root: Path, real_root: str, seen: dict, violation: dict, s: dict) -> None:
    for rel, size in _list_files(root).items():
        if seen.get(rel) == size:
            continue
        full = os.path.realpath(root / rel)
        if not (full == real_root or full.startswith(real_root + os.sep)):
            run.emit("violation", path=rel)
            violation["hit"] = True
            if s.get("stop_on_escape"):
                run.cancel.set()
            continue
        seen[rel] = size
        run.emit("file", path=rel, size=size)
