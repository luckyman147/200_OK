"""Pure diff helpers for shared project revisions (state sections + source code manifest)."""
from __future__ import annotations

_TOP_KEYS = ("description", "hours", "params", "status", "draft", "items", "notes")


def compute_diff(rev_a: dict, rev_b: dict) -> dict:
    """Compare two revision snapshots + code manifests and return changed sections and files."""
    sa, sb = rev_a.get("snapshot") or {}, rev_b.get("snapshot") or {}
    sections: list[str] = [k for k in _TOP_KEYS if sa.get(k) != sb.get(k)]
    pa, pb = sa.get("plan") or {}, sb.get("plan") or {}
    if pa != pb:
        for k in sorted(set(pa) | set(pb)):
            if pa.get(k) != pb.get(k):
                sections.append(f"plan.{k}")
    ma, mb = rev_a.get("code_manifest") or {}, rev_b.get("code_manifest") or {}
    ka, kb = set(ma), set(mb)
    return {
        "from_version": rev_a.get("version"),
        "to_version": rev_b.get("version"),
        "sections_changed": sections,
        "files": {
            "added": sorted(kb - ka),
            "removed": sorted(ka - kb),
            "modified": sorted(k for k in (ka & kb) if ma[k] != mb[k]),
        },
    }
