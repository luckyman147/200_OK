"""GitHub research: Search API with ETag caching and rate-limit handling."""
from __future__ import annotations

import base64
import json
import threading
import time
from typing import Optional

import httpx

from . import db

API = "https://api.github.com"
SERVICE = "council"


# One pooled client per host family, reused by every request (and every thread), so repeated calls skip the
# TCP/TLS handshake. httpx.Client is thread-safe.
_clients: dict[str, httpx.Client] = {}
_clients_lock = threading.Lock()


def _client(kind: str) -> httpx.Client:
    c = _clients.get(kind)
    if c is None:
        with _clients_lock:
            c = _clients.get(kind)
            if c is None:
                limits = httpx.Limits(max_connections=32, max_keepalive_connections=16)
                c = _clients[kind] = (httpx.Client(timeout=8, follow_redirects=True, limits=limits) if kind == "raw"
                                      else httpx.Client(timeout=20, limits=limits))
    return c


class RateLimited(Exception):
    def __init__(self, seconds: int):
        super().__init__(f"GitHub is rate limiting searches for {seconds} seconds")
        self.seconds = seconds


def get_token() -> Optional[str]:
    try:
        import keyring
        return keyring.get_password(SERVICE, "github")
    except Exception:
        return None


def set_token(token: str) -> bool:
    try:
        import keyring
        if token:
            keyring.set_password(SERVICE, "github", token)
        else:
            try:
                keyring.delete_password(SERVICE, "github")
            except Exception:
                pass
        return True
    except Exception:
        return False


def _headers(extra: Optional[dict] = None) -> dict:
    h = {"Accept": "application/vnd.github+json", "User-Agent": "council-app",
         "X-GitHub-Api-Version": "2022-11-28"}
    t = get_token()
    if t:
        h["Authorization"] = f"Bearer {t}"
    if extra:
        h.update(extra)
    return h


def _get(path: str, params: Optional[dict] = None, accept: Optional[str] = None) -> str:
    """GET with an ETag cache. Returns the response body text."""
    key = path + "?" + json.dumps(params or {}, sort_keys=True) + (accept or "")
    cached = db.one("SELECT etag, body FROM http_cache WHERE url=?", (key,))
    headers = _headers({"Accept": accept} if accept else None)
    if cached and cached["etag"]:
        headers["If-None-Match"] = cached["etag"]
    r = _client("api").get(API + path, params=params, headers=headers)
    if r.status_code == 304 and cached:
        return cached["body"]
    if r.status_code in (403, 429):
        remaining = r.headers.get("x-ratelimit-remaining")
        retry = r.headers.get("retry-after")
        reset = r.headers.get("x-ratelimit-reset")
        if retry or remaining == "0":
            wait = int(retry) if retry else max(1, int(reset or 0) - int(time.time()))
            raise RateLimited(min(wait, 3600))
    if r.status_code == 422:
        return json.dumps({"items": []})
    r.raise_for_status()
    db.x("INSERT OR REPLACE INTO http_cache(url,etag,body,fetched_at) VALUES(?,?,?,?)",
         (key, r.headers.get("etag", ""), r.text, db.now()))
    return r.text


def search_repos(query: str, per_page: int = 6) -> list[dict]:
    body = json.loads(_get("/search/repositories",
                           {"q": query, "sort": "stars", "order": "desc", "per_page": per_page}))
    out = []
    for it in body.get("items", []):
        out.append({"full_name": it["full_name"], "url": it["html_url"],
                    "stars": it.get("stargazers_count", 0), "description": it.get("description") or "",
                    "language": it.get("language") or "", "topics": it.get("topics", []),
                    "pushed_at": it.get("pushed_at", ""), "forks": it.get("forks_count", 0),
                    "open_issues": it.get("open_issues_count", 0),
                    "license": (it.get("license") or {}).get("spdx_id") or ""})
    return out


# ------------------------------------------------------------ dependency manifests
# raw.githubusercontent.com is not part of the API rate limit, so reading a few
# manifest files per repository is free and shows which frameworks it really uses.
MANIFESTS = ["package.json", "requirements.txt", "pyproject.toml", "pubspec.yaml", "go.mod",
             "Cargo.toml", "composer.json", "Gemfile", "pom.xml"]


def parse_deps(name: str, text: str) -> list[str]:
    import re
    deps: list[str] = []
    try:
        if name == "package.json":
            d = json.loads(text)
            deps = list(d.get("dependencies", {})) + list(d.get("devDependencies", {}))
        elif name == "requirements.txt":
            deps = [m.group(1) for ln in text.splitlines() if (m := re.match(r"^\s*([A-Za-z0-9_.\-]+)", ln)) and not ln.lstrip().startswith("#")]
        elif name in ("pyproject.toml", "Cargo.toml"):
            import tomllib
            d = tomllib.loads(text)
            if name == "Cargo.toml":
                deps = list(d.get("dependencies", {}))
            else:
                deps = [re.split(r"[<>=!~\[ ;]", x, 1)[0] for x in d.get("project", {}).get("dependencies", [])]
                deps += list(d.get("tool", {}).get("poetry", {}).get("dependencies", {}))
        elif name == "pubspec.yaml":
            deps = re.findall(r"^\s{2}([a-z_0-9]+):", text, re.M)
        elif name == "go.mod":
            deps = re.findall(r"^\s*([\w./\-]+)\s+v[\d.]+", text, re.M)
        elif name == "composer.json":
            deps = list(json.loads(text).get("require", {}))
        elif name == "Gemfile":
            deps = re.findall(r"^\s*gem\s+['\"]([^'\"]+)['\"]", text, re.M)
        elif name == "pom.xml":
            deps = re.findall(r"<artifactId>([^<]+)</artifactId>", text)
    except Exception:
        return []
    seen, out = set(), []
    for d in deps:
        if d and d != "python" and d not in seen:
            seen.add(d)
            out.append(d)
    return out[:40]


def fetch_manifests(full_name: str) -> dict[str, list[str]]:
    """Return {manifest file: [dependency names]} for the files this repo has at its root."""
    from concurrent.futures import ThreadPoolExecutor

    def one(name: str):
        try:
            r = _client("raw").get(f"https://raw.githubusercontent.com/{full_name}/HEAD/{name}")
            if r.status_code == 200:
                return name, parse_deps(name, r.text[:60000])
        except Exception:
            pass
        return name, None

    found: dict[str, list[str]] = {}
    with ThreadPoolExecutor(max_workers=len(MANIFESTS)) as ex:
        for name, deps in ex.map(one, MANIFESTS):
            if deps:
                found[name] = deps
    return found


def readme_excerpt(full_name: str, limit: int = 2500) -> str:
    try:
        body = json.loads(_get(f"/repos/{full_name}/readme"))
        text = base64.b64decode(body.get("content", "")).decode("utf-8", errors="replace")
        return text[:limit]
    except RateLimited:
        raise
    except Exception:
        return ""


def parse_repo_url(text: str) -> Optional[str]:
    """'https://github.com/owner/name/...' or 'owner/name' -> 'owner/name', else None."""
    import re
    m = re.search(r"github\.com/([\w.\-]+)/([\w.\-]+)", text) or re.fullmatch(r"\s*([\w.\-]+)/([\w.\-]+)\s*", text)
    if not m:
        return None
    name = m.group(2)
    if name.endswith(".git"):
        name = name[:-4]
    return f"{m.group(1)}/{name}"


def fetch_issues(full_name: str, limit: int = 5) -> list[dict]:
    """Most discussed open issues of a repo: a window into what its users complain about."""
    try:
        rows = json.loads(_get(f"/repos/{full_name}/issues",
                               {"state": "open", "sort": "comments", "direction": "desc", "per_page": limit * 2}))
    except RateLimited:
        raise
    except Exception:
        return []
    out = []
    for it in rows if isinstance(rows, list) else []:
        if it.get("pull_request"):
            continue
        out.append({"title": (it.get("title") or "")[:140], "url": it.get("html_url", ""),
                    "comments": it.get("comments", 0), "snippet": (it.get("body") or "")[:200].replace("\n", " ")})
        if len(out) >= limit:
            break
    return out


def repo_info(full_name: str) -> Optional[dict]:
    """One repository's details in the same shape as a search result, or None when it cannot be read."""
    try:
        it = json.loads(_get(f"/repos/{full_name}"))
    except RateLimited:
        raise
    except Exception:
        return None
    if not isinstance(it, dict) or not it.get("full_name"):
        return None
    return {"full_name": it["full_name"], "url": it.get("html_url", ""), "stars": it.get("stargazers_count", 0),
            "description": it.get("description") or "", "language": it.get("language") or "",
            "topics": it.get("topics", []), "pushed_at": it.get("pushed_at", ""), "forks": it.get("forks_count", 0),
            "open_issues": it.get("open_issues_count", 0), "license": (it.get("license") or {}).get("spdx_id") or ""}


_SKIP_DIRS = ("node_modules/", "dist/", "build/", ".git/", "vendor/", "__pycache__/", ".next/", "target/")


def fetch_tree(full_name: str, cap: int = 80) -> list[str]:
    """The top of a repository's file tree (a few levels deep): a quick view of how it is organised."""
    try:
        body = json.loads(_get(f"/repos/{full_name}/git/trees/HEAD", {"recursive": "1"}))
    except RateLimited:
        raise
    except Exception:
        return []
    paths = [t["path"] for t in body.get("tree", []) if t.get("type") == "blob" and t["path"].count("/") <= 2
             and not any(d in t["path"] + "/" for d in _SKIP_DIRS)]
    return sorted(paths, key=lambda p: (p.count("/"), p))[:cap]


def fetch_pulls(full_name: str, limit: int = 5) -> list[dict]:
    try:
        rows = json.loads(_get(f"/repos/{full_name}/pulls", {"state": "all", "per_page": limit}))
    except RateLimited:
        raise
    except Exception:
        return []
    return [{"title": (p.get("title") or "")[:140], "url": p.get("html_url", ""), "merged": bool(p.get("merged_at"))}
            for p in rows if isinstance(rows, list) and isinstance(p, dict)][:limit]


def fetch_discussions(full_name: str, limit: int = 5) -> list[dict]:
    """Recent discussions. GitHub only serves these through GraphQL, which needs a token."""
    tok = get_token()
    if not tok or "/" not in full_name:
        return []
    owner, name = full_name.split("/", 1)
    q = ("query($o:String!,$n:String!,$k:Int!){repository(owner:$o,name:$n){discussions(first:$k,"
         "orderBy:{field:UPDATED_AT,direction:DESC}){nodes{title url bodyText comments{totalCount}}}}}")
    try:
        r = _client("api").post(API + "/graphql", headers=_headers(), json={"query": q, "variables": {"o": owner, "n": name, "k": limit}})
        r.raise_for_status()
        nodes = r.json()["data"]["repository"]["discussions"]["nodes"]
    except Exception:
        return []
    return [{"title": (d.get("title") or "")[:140], "url": d.get("url", ""), "comments": (d.get("comments") or {}).get("totalCount", 0),
             "snippet": _snip(d.get("bodyText"))} for d in nodes if d]


# ------------------------------------------------------------ public web evidence
# Keyless public APIs, fetched by the backend (not by the model), so every provider gets the same evidence.
def _snip(text: str, n: int = 200) -> str:
    return " ".join((text or "").split())[:n]


def _hn(query: str, per: int = 4) -> list[dict]:
    r = _client("raw").get("https://hn.algolia.com/api/v1/search",
                           params={"query": query, "tags": "story", "hitsPerPage": per})
    r.raise_for_status()
    return [{"source": "Hacker News", "title": _snip(h.get("title"), 140),
             "url": h.get("url") or f"https://news.ycombinator.com/item?id={h.get('objectID')}",
             "score": h.get("points") or 0, "snippet": _snip(h.get("story_text"))}
            for h in r.json().get("hits", []) if h.get("title")]


def _reddit(query: str, per: int = 4) -> list[dict]:
    r = _client("raw").get("https://www.reddit.com/search.json",
                           params={"q": query, "limit": per, "sort": "relevance"},
                           headers={"User-Agent": "council-app/1.0 (idea research)"})
    r.raise_for_status()
    out = []
    for c in r.json().get("data", {}).get("children", []):
        d = c.get("data", {})
        if d.get("title"):
            out.append({"source": f"Reddit r/{d.get('subreddit', '')}", "title": _snip(d["title"], 140),
                        "url": "https://www.reddit.com" + d.get("permalink", ""),
                        "score": d.get("score", 0), "snippet": _snip(d.get("selftext"))})
    return out


def _so(query: str, per: int = 3) -> list[dict]:
    r = _client("raw").get("https://api.stackexchange.com/2.3/search/advanced",
                           params={"order": "desc", "sort": "relevance", "q": query, "site": "stackoverflow", "pagesize": per})
    r.raise_for_status()
    return [{"source": "Stack Overflow", "title": _snip(h.get("title"), 140), "url": h.get("link", ""),
             "score": h.get("score", 0), "snippet": "answered" if h.get("is_answered") else "unanswered"}
            for h in r.json().get("items", []) if h.get("title") and h.get("link")]


def web_evidence(queries: list[str], cap: int = 24) -> tuple[list[dict], list[str]]:
    """Search Hacker News, Reddit and Stack Overflow for each query. Returns (deduped items, problems). Never raises."""
    items: list[dict] = []
    problems: list[str] = []
    seen: set[str] = set()
    for q in queries[:6]:
        for fn in (_hn, _reddit, _so):
            try:
                for it in fn(q):
                    if it["url"] not in seen and len(items) < cap:
                        seen.add(it["url"])
                        items.append(it)
            except Exception as e:  # noqa: BLE001 - a down source must not stop the run
                msg = f"{fn.__name__.strip('_')}: {str(e)[:80]}"
                if msg not in problems:
                    problems.append(msg)
    return items, problems


def rate_status() -> dict:
    try:
        r = _client("api").get(API + "/rate_limit", headers=_headers(), timeout=10)
        s = r.json().get("resources", {}).get("search", {})
        return {"ok": True, "search_remaining": s.get("remaining"), "search_limit": s.get("limit"),
                "reset_in": max(0, int(s.get("reset", 0)) - int(time.time())),
                "has_token": bool(get_token())}
    except Exception as e:
        return {"ok": False, "error": str(e)[:160], "has_token": bool(get_token())}
