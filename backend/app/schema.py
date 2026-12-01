"""Pydantic models for the plan and for LLM replies."""
from __future__ import annotations

import json
import re
from typing import Literal, Optional, Type, TypeVar

from pydantic import BaseModel, Field, ValidationError, field_validator

T = TypeVar("T", bound=BaseModel)


class Feature(BaseModel):
    title: str
    priority: Literal["must", "should", "could"] = "should"
    why: str = ""


class Stack(BaseModel):
    frontend: str = ""
    backend: str = ""
    data: str = ""
    ai: str = ""


class Milestone(BaseModel):
    title: str
    hours: float = 1


class FileSpec(BaseModel):
    path: str
    purpose: str = ""


class Requirement(BaseModel):
    id: str = ""
    text: str
    priority: str = "must"


def _objects(value, key: str, prefix: str = ""):
    """Models sometimes answer a list of plain strings where objects are asked for. Accept both: a string becomes {key: string}."""
    if not isinstance(value, list):
        return value
    out = []
    for i, item in enumerate(value, 1):
        if isinstance(item, str):
            item = {key: item}
        if isinstance(item, dict) and prefix and not item.get("id"):
            item = {**item, "id": f"{prefix}{i}"}
        out.append(item)
    return out


class Requirements(BaseModel):
    functional: list[Requirement] = Field(default_factory=list)
    non_functional: list[Requirement] = Field(default_factory=list)

    @field_validator("functional", mode="before")
    @classmethod
    def _fr(cls, v):
        return _objects(v, "text", "FR")

    @field_validator("non_functional", mode="before")
    @classmethod
    def _nfr(cls, v):
        return _objects(v, "text", "NFR")


class Story(BaseModel):
    id: str = ""
    as_a: str = ""
    i_want: str = ""
    so_that: str = ""
    acceptance: list[str] = Field(default_factory=list)


class Architecture(BaseModel):
    summary: str = ""
    components: list[str] = Field(default_factory=list)


class DbTable(BaseModel):
    table: str
    fields: list[str] = Field(default_factory=list)
    notes: str = ""


class ApiEndpoint(BaseModel):
    method: str = ""
    path: str = ""
    purpose: str = ""
    request: str = ""
    response: str = ""


class Testing(BaseModel):
    strategy: str = ""
    cases: list[str] = Field(default_factory=list)


class Structure(BaseModel):
    """Which project structure rules (BigBang preset and language) this plan follows. Set by the backend, not the model."""
    preset: str = ""
    language: str = ""


class Plan(BaseModel):
    name: str
    pitch: str
    target_user: str = ""
    # The specification. All optional, so plans made before it existed still load.
    objectives: list[str] = Field(default_factory=list)
    requirements: Requirements = Field(default_factory=Requirements)
    stories: list[Story] = Field(default_factory=list)
    architecture: Architecture = Field(default_factory=Architecture)
    database: list[DbTable] = Field(default_factory=list)
    api: list[ApiEndpoint] = Field(default_factory=list)
    testing: Testing = Field(default_factory=Testing)
    constraints: list[str] = Field(default_factory=list)
    structure: Structure = Field(default_factory=Structure)

    @field_validator("stories", mode="before")
    @classmethod
    def _stories(cls, v):
        return _objects(v, "i_want", "US")

    @field_validator("database", mode="before")
    @classmethod
    def _db(cls, v):
        return _objects(v, "table")

    @field_validator("api", mode="before")
    @classmethod
    def _api(cls, v):
        return _objects(v, "purpose")

    @field_validator("features", mode="before")
    @classmethod
    def _features(cls, v):
        return _objects(v, "title")

    @field_validator("milestones", mode="before")
    @classmethod
    def _milestones(cls, v):
        return _objects(v, "title")
    features: list[Feature] = Field(default_factory=list)
    differentiators: list[str] = Field(default_factory=list)
    stack: Stack = Field(default_factory=Stack)
    milestones: list[Milestone] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    file_tree: list[FileSpec] = Field(default_factory=list)


class BuildTask(BaseModel):
    id: str
    title: str = ""
    kind: str = "feature"
    files: list[str] = Field(default_factory=list)
    depends_on: list[str] = Field(default_factory=list)


class TaskGraph(BaseModel):
    tasks: list[BuildTask]


class Queries(BaseModel):
    queries: list[str]


class Framework(BaseModel):
    name: str
    usage: str = ""


class RepoSummary(BaseModel):
    repo: str
    stack: str = ""
    gap: str = ""
    summary: str = ""
    frameworks: list[Framework] = Field(default_factory=list)
    advantages: list[str] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)


class Summaries(BaseModel):
    items: list[RepoSummary]


class Note(BaseModel):
    anchor: str
    note: str


class Decision(BaseModel):
    topic: str
    note_ids: list[int] = Field(default_factory=list)
    decision: str
    rationale: str = ""


class Synthesis(BaseModel):
    decisions: list[Decision] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)


class Notes(BaseModel):
    notes: list[Note]


# ---- brainstorm (multi-agent idea fusion)
class DigestItem(BaseModel):
    name: str
    evidence: list[int] = Field(default_factory=list)
    kind: str = "idea"
    problem: str = ""
    audience: str = ""
    solution: str = ""
    stack: str = ""
    features: list[str] = Field(default_factory=list)
    gaps: list[str] = Field(default_factory=list)
    complaints: list[str] = Field(default_factory=list)


class Digest(BaseModel):
    items: list[DigestItem]
    queries: list[str] = Field(default_factory=list)


class Links(BaseModel):
    links: list[str]


class ConceptDraft(BaseModel):
    title: str
    problem: str = ""
    idea: str = ""
    demo: str = ""
    built_from: list[str] = Field(default_factory=list)


class Concepts(BaseModel):
    concepts: list[ConceptDraft]


class Annot(BaseModel):
    n: int
    market: str = ""
    technical: str = ""
    critic: str = ""
    sources: list[str] = Field(default_factory=list)
    duplicate_of: Optional[int] = None
    feasibility_score: Optional[float] = None


class Finding(BaseModel):
    text: str
    kind: str = "finding"
    evidence: list[int] = Field(default_factory=list)


class Findings(BaseModel):
    items: list[Finding]


class IdeaDraft(BaseModel):
    title: str
    problem: str = ""
    solution: str = ""
    target_users: str = ""
    inspiration: list[int] = Field(default_factory=list)
    differentiation: str = ""
    feasibility: str = ""
    risks: list[str] = Field(default_factory=list)
    mvp: str = ""


class Ideas(BaseModel):
    ideas: list[IdeaDraft]


class FinalIdea(BaseModel):
    from_n: list[int] = Field(default_factory=list)
    title: str
    problem: str = ""
    solution: str = ""
    target_users: str = ""
    differentiation: str = ""
    feasibility: str = ""
    risks: list[str] = Field(default_factory=list)
    mvp: str = ""
    score: float = 50
    why: str = ""
    experiment: str = ""


class Chief(BaseModel):
    ideas: list[FinalIdea]
    feedback: str = ""


class Annotations(BaseModel):
    items: list[Annot]


class Ranked(BaseModel):
    n: int
    score: float = 50
    why: str = ""
    risks: list[str] = Field(default_factory=list)
    experiment: str = ""


class Ranking(BaseModel):
    ranked: list[Ranked]
    feedback: str = ""


class Refined(BaseModel):
    title: str
    problem: str = ""
    idea: str = ""
    demo: str = ""


class Optimization(BaseModel):
    pitch: str = ""
    build: list[str] = Field(default_factory=list)
    cut: list[str] = Field(default_factory=list)
    differentiators: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    steps: list[str] = Field(default_factory=list)
    questions: list[str] = Field(default_factory=list)


class OptimizeReply(BaseModel):
    reply: str
    optimization: Optimization


class ChatReply(BaseModel):
    reply: str
    plan: Plan


class LLMJsonError(ValueError):
    pass


def extract_json(text: str) -> str:
    """Return the first balanced {...} block in text (handles code fences and chatter)."""
    start = text.find("{")
    if start < 0:
        raise LLMJsonError("no JSON object found in reply")
    depth, in_str, esc = 0, False, False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    raise LLMJsonError("JSON object was cut off")


def parse_model(model: Type[T], text: str) -> T:
    try:
        return model.model_validate_json(extract_json(text))
    except ValidationError as e:
        raise LLMJsonError(_short_errors(e)) from e
    except ValueError as e:
        raise LLMJsonError(str(e)) from e


def _short_errors(e: ValidationError) -> str:
    parts = []
    for err in e.errors()[:6]:
        loc = ".".join(str(p) for p in err["loc"])
        parts.append(f"{loc}: {err['msg']}")
    return "; ".join(parts)


def slugify(text: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "-", text.strip().lower()).strip("-")
    return s[:40] or "project"
