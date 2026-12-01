"""Project structure rules, from the BigBang skill (MIT, app/bigbang/): a preset (strict, prototype, library) and a language
profile decide how small files stay, how many files a folder may hold, how files are named, and which project files
(AGENTS.md, editor and formatter config, changelog) every generated project starts with.

Used in three places:
  planning   the specification writer is told the rules, and the plan's file tree is checked against them
  approval   a "Project structure" check lists what the file tree gets wrong
  build      the backend writes AGENTS.md and the config files before any code, and every build task is told the rules
"""
from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path
from typing import Optional

from .schema import Plan, Structure

DATA = Path(__file__).parent / "bigbang"
VERSION = "1.1.0"
PRESETS = {
    "strict": "Enterprise: small files, three files per folder, tests, full process",
    "prototype": "Fast and loose: essential quality rules only",
    "library": "Public package: API surface, docs, backward compatibility",
}
DEFAULT_PRESET = "strict"
LANGUAGES = ("python", "javascript", "go", "rust")

_KEYWORDS = {
    "python": ("python", "fastapi", "flask", "django", "pytest", "streamlit", "uvicorn", "pydantic"),
    "javascript": ("node", "react", "vue", "svelte", "express", "next", "vite", "typescript", "javascript", "npm", "electron", "nest",
                   "angular", "nuxt", "astro", "deno", "bun"),
    "go": ("golang", "gin", "fiber", "echo framework", " go "),
    "rust": ("rust", "actix", "axum", "rocket", "tokio"),
}
NON_CODE = {".md", ".json", ".yml", ".yaml", ".toml", ".txt", ".html", ".css", ".svg", ".png", ".jpg", ".ico", ".lock", ".env", ".cfg", ".ini"}
SNAKE = re.compile(r"^[a-z0-9]+(_[a-z0-9]+)*$")


def load_preset(name: str) -> dict:
    name = name if name in PRESETS else DEFAULT_PRESET
    return json.loads((DATA / f"{name}.json").read_text(encoding="utf-8"))


def profile(language: str) -> dict:
    f = DATA / "languages" / f"{language}.json"
    return json.loads(f.read_text(encoding="utf-8")) if language in LANGUAGES and f.exists() else {}


def detect_language(stack: dict) -> str:
    """The language of the project, read from its stack. The backend decides first, then the frontend, then the data layer."""
    for key in ("backend", "frontend", "data", "ai"):
        text = f" {str(stack.get(key, '')).lower()} "
        if not text.strip():
            continue
        scores = {lang: sum(1 for k in kws if k in text) for lang, kws in _KEYWORDS.items()}
        best = max(scores, key=lambda k: scores[k])
        if scores[best]:
            return best
    return ""


def limits(preset: str) -> dict:
    """The numbers that shape a plan's file tree."""
    r = load_preset(preset)["rules"]
    size, folder, tests = r.get("file-size-limit", {}), r.get("folder-structure", {}), r.get("testing", {})
    return {"max_lines": size.get("maxLines") if size.get("enabled") else None,
            "max_files": folder.get("maxFilesPerDir") if folder.get("enabled") else None,
            "tests": bool(tests.get("enabled")), "coverage": tests.get("coverageThreshold", 0),
            "changelog": bool(r.get("changelog")), "rules": r}


def for_plan(plan: Plan, preset: Optional[str] = None) -> Structure:
    """The structure settings of a plan: the preset it already uses (or the given one) and the language its stack implies."""
    p = preset or plan.structure.preset or DEFAULT_PRESET
    return Structure(preset=p if p in PRESETS else DEFAULT_PRESET, language=detect_language(plan.stack.model_dump()))


# ------------------------------------------------------------------ planning
def prompt_block(structure: Optional[Structure] = None, preset: Optional[str] = None) -> str:
    """The structure rules as text for the specification writer and the build tasks."""
    p = (structure.preset if structure and structure.preset else preset) or DEFAULT_PRESET
    lang = structure.language if structure else ""
    lim = limits(p)
    prof = profile(lang)
    lines = ["PROJECT STRUCTURE RULES (they decide the file_tree and how every file is written):"]
    if lim["max_lines"]:
        lines.append(f"- Keep every file under {lim['max_lines']} lines; split by responsibility before it grows.")
    if lim["max_files"]:
        lines.append(f"- At most {lim['max_files']} files in any one folder (the project root excepted). Group code by feature "
                     "(src/features/<feature>/), shared code in src/shared/, core setup in src/core/, tests in tests/ mirroring src/, "
                     "and open a sub-folder before a folder needs another file.")
    lines.append("- One responsibility per file and per function. Build only what the requirements need (no speculative code).")
    naming = prof.get("naming")
    if naming:
        lines.append(f"- {prof['label']} naming: files {naming['files']}; functions {naming['functions']}; classes {naming['classes']}; "
                     f"constants {naming['constants']}.")
    else:
        lines.append("- Name files by the language's convention: snake_case for Python, Go and Rust; kebab-case, camelCase or PascalCase for JavaScript.")
    if lim["tests"]:
        fw = prof.get("testing", {}).get("framework", "the language's usual test framework")
        lines.append(f"- Include tests ({fw}) in tests/ for every functional requirement; list them in the file tree.")
    lines.append("- Never put secrets or absolute paths in the code; configuration comes from environment variables (.env.example lists them).")
    lines.append("- AGENTS.md, .editorconfig, the formatter config and CHANGELOG.md are added automatically; do not list them in the file tree.")
    return "\n".join(lines)


def validate_structure(paths: list[str], structure: Structure) -> list[str]:
    """What a file tree gets wrong under the plan's structure rules (empty list = fine). Only checks what a path list can show."""
    if not structure.preset or not paths:
        return []
    lim = limits(structure.preset)
    prof = profile(structure.language)
    problems: list[str] = []
    norm = [p.replace("\\", "/").strip("/") for p in paths]
    if lim["max_files"]:
        per: dict[str, int] = {}
        for p in norm:
            d = p.rsplit("/", 1)[0] if "/" in p else ""
            if d:
                per[d] = per.get(d, 0) + 1
        for d, n in sorted(per.items()):
            if n > lim["max_files"]:
                problems.append(f"{d}/ has {n} files (at most {lim['max_files']}); split it into feature folders")
    if structure.language in ("python", "go", "rust"):
        for p in norm:
            name = p.rsplit("/", 1)[-1]
            stem, dot, ext = name.rpartition(".")
            if dot and f".{ext}" not in NON_CODE and stem and not stem.startswith("__") and not SNAKE.match(stem):
                problems.append(f"{p}: {prof.get('label', structure.language)} files use snake_case")
    if lim["tests"] and not any(re.search(r"(^|/)(tests?|__tests__)/|(^|/)test_|\.(test|spec)\.|_test\.", p) for p in norm):
        problems.append("no tests are listed in the file tree")
    return problems


# ------------------------------------------------------------------ the project files
def _rules_md(structure: Structure) -> str:
    lim = limits(structure.preset)
    prof = profile(structure.language)
    r = lim["rules"]
    out: list[str] = []

    def add(title: str, *bullets: str) -> None:
        out.append(f"## {len(out) + 1}. {title}\n" + "\n".join(f"- {b}" for b in bullets) + "\n")

    if r.get("solid-principles"):
        add("SOLID", "One reason to change per class or function.", "Extend by adding code, not by editing what works.",
            "Depend on abstractions, not concrete implementations.")
    if r.get("yagni"):
        add("YAGNI", "Build only what a requirement asks for. No speculative options, hooks or layers.")
    if r.get("design-patterns"):
        add("Design patterns", "Use an established pattern only where it solves a real problem the code has today.")
    if lim["max_lines"]:
        add("File size", f"At most {lim['max_lines']} lines per file. Split by responsibility before reaching it.")
    if lim["max_files"]:
        add("Folder structure", f"At most {lim['max_files']} files per folder (the root excepted). Group by feature under src/features/, "
                                "shared code in src/shared/, tests in tests/. Open a sub-folder before a folder needs another file.")
    if r.get("naming-conventions"):
        n = prof.get("naming")
        add("Naming", *( [f"Files: {n['files']}.", f"Functions: {n['functions']}. Classes: {n['classes']}. Constants: {n['constants']}.",
                          f"Booleans: {n['booleans']}."] if n else ["Follow the language's naming convention and be consistent."]))
    if r.get("documentation"):
        add("Documentation", "Every public function, class and module has a doc comment saying what it does and what it returns.")
    if r.get("shareability"):
        add("Shareability", "No secrets, absolute paths or machine-specific settings in the repository. Use .env.example for configuration.")
    if r.get("single-responsibility"):
        add("Single responsibility", "A function does one thing; a file holds one concept.")
    if r.get("conventional-commits"):
        add("Commits", "Conventional Commits: feat:, fix:, docs:, refactor:, test:, chore:.")
    if lim["tests"]:
        t = prof.get("testing", {})
        add("Testing", f"Framework: {t.get('framework', 'the language standard')}; files: {t.get('filePattern', 'test files')}.",
            f"Coverage target: {lim['coverage']}%." if lim["coverage"] else "Cover every functional requirement with at least one test.",
            "Never delete or weaken a test to make it pass.")
    if r.get("security"):
        add("Security", "Validate all input at the boundary. Parameterize queries. Never log secrets. Keep dependencies audited.")
    if r.get("error-handling"):
        add("Error handling", "No empty catch or except blocks. Return structured, typed errors; fail loudly at the edges.")
    if r.get("performance"):
        add("Performance", "No N+1 queries. Load lazily. Measure before optimizing.")
    if r.get("dependency-rules"):
        add("Dependencies", "Prefer the standard library. Pin versions. Add a dependency only when it removes real work.")
    if r.get("type-safety") and prof.get("typeSafety"):
        add("Type safety", f"{prof.get('typeSystem', 'Typed code')}, strict mode. Explicit return types.")
    if r.get("api-design") and structure.language != "go":
        add("API design", "Versioned, documented endpoints with consistent error shapes.")
    if r.get("logging-observability"):
        add("Logging", "Structured logs. A health-check endpoint for services.")
    return "\n".join(out)


def agents_md(plan: Plan, structure: Structure) -> str:
    prof = profile(structure.language)
    lim = limits(structure.preset)
    tools = f"Formatter: {prof['formatter']}. Linter: {prof['linter']}." if prof else ""
    layout = "\n".join(f"- {f.path}: {f.purpose}" for f in plan.file_tree[:30]) or "- (see the repository)"
    return (f"<!-- Generated by BigBang v{VERSION} on {date.today().isoformat()} -->\n"
            f"# {plan.name}: rules for AI agents and contributors\n\n{plan.pitch}\n\n"
            f"Preset: **{structure.preset}**. Language: **{prof.get('label', structure.language or 'any')}**. {tools}\n\n"
            f"These rules keep the code small, readable and easy to change. Follow them in every edit.\n\n"
            f"{_rules_md(structure)}\n"
            f"## Planned layout\n{layout}\n")


def _editorconfig() -> str:
    return ("root = true\n\n[*]\ncharset = utf-8\nend_of_line = lf\ninsert_final_newline = true\ntrim_trailing_whitespace = true\n"
            "indent_style = space\nindent_size = 2\n\n[*.{py,rs}]\nindent_size = 4\n\n[*.go]\nindent_style = tab\n\n[Makefile]\nindent_style = tab\n")


def _format_config(language: str) -> dict[str, str]:
    if language == "python":
        return {"ruff.toml": 'line-length = 88\ntarget-version = "py311"\n\n[lint]\nselect = ["E", "F", "I", "N", "UP", "B"]\n'}
    if language == "javascript":
        return {".prettierrc": '{\n  "semi": true,\n  "singleQuote": true,\n  "trailingComma": "all",\n  "printWidth": 100\n}\n'}
    if language == "go":
        return {".golangci.yml": 'run:\n  timeout: 3m\nlinters:\n  enable:\n    - gofmt\n    - govet\n    - errcheck\n    - staticcheck\n'}
    if language == "rust":
        return {"rustfmt.toml": 'max_width = 100\nedition = "2021"\n'}
    return {}


def project_files(plan: Plan, structure: Structure) -> dict[str, str]:
    """The files every generated project starts with. The backend writes them, not the model."""
    lim = limits(structure.preset)
    files = {"AGENTS.md": agents_md(plan, structure), ".editorconfig": _editorconfig(),
             ".env.example": "# Copy to .env and fill in. Never commit real secrets.\n",
             "bigbang.config.json": json.dumps({**{k: v for k, v in load_preset(structure.preset).items() if k != "$schema"},
                                                "language": structure.language}, indent=2) + "\n"}
    if lim["changelog"]:
        files["CHANGELOG.md"] = "# Changelog\n\nAll notable changes to this project are documented here (Keep a Changelog, SemVer).\n\n## [Unreleased]\n"
    files.update(_format_config(structure.language))
    return files


def write_project_files(root: Path, plan: Plan, structure: Structure) -> list[str]:
    """Write the starting files into the build folder. Existing files are never overwritten. Returns what was written."""
    written = []
    for rel, text in project_files(plan, structure).items():
        target = root / rel
        if target.exists():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        written.append(rel)
    return written
