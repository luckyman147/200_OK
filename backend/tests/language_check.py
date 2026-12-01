"""Ask the AI to edit a plan while the app language is French, then Arabic, and check the replies.
Backend on :8123 (token e2e) with a session that already has a plan.
Usage: python tests/language_check.py <session id>"""
import re
import sys

import httpx

c = httpx.Client(base_url="http://127.0.0.1:8123", headers={"Authorization": "Bearer e2e"}, timeout=600)
pid = sys.argv[1]
ARABIC = re.compile(r"[؀-ۿ]")
FRENCH_HINTS = re.compile(r"\b(le|la|les|des|une|un|et|pour|avec|sans|dans|ajout|ajouté|fonctionnalité|plan)\b", re.I)


def run(lang, message):
    assert c.put("/settings", json={"language": lang}).json()["language"] == lang
    r = c.post(f"/projects/{pid}/plan/chat", json={"message": message})
    assert r.status_code == 200, r.text
    return r.json()


fr = run("fr", "Add a feature: send a weekly price summary by SMS.")
print("FR reply:", fr["reply"])
new_titles = [f["title"] for f in fr["plan"]["features"]]
print("FR features:", new_titles)
assert FRENCH_HINTS.search(fr["reply"]) and not ARABIC.search(fr["reply"]), "reply is not French"

ar = run("ar", "Add a feature: let buyers rate farmers after each order.")
print("AR reply:", ar["reply"])
print("AR features:", [f["title"] for f in ar["plan"]["features"]])
assert ARABIC.search(ar["reply"]), "reply is not Arabic"
assert any(ARABIC.search(f["title"]) for f in ar["plan"]["features"]), "plan feature titles are not Arabic"
# fixed values and paths must stay untouched
assert all(f["priority"] in ("must", "should", "could") for f in ar["plan"]["features"])
assert all(not ARABIC.search(f["path"]) for f in ar["plan"]["file_tree"]), "file paths must stay in English"

c.put("/settings", json={"language": "en"})
print("LANGUAGE OK")
