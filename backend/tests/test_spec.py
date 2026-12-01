import os
import sys
import tempfile
from pathlib import Path

_tmp = tempfile.mkdtemp(prefix="council-spec-test-")
os.environ["COUNCIL_DATA"] = _tmp
os.environ["COUNCIL_TOKEN"] = "t0k"
os.environ["COUNCIL_NO_WARMUP"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

from app import db, pipeline, spec  # noqa: E402
from app.main import app  # noqa: E402
from app.schema import Plan  # noqa: E402

AUTH = {"Authorization": "Bearer t0k"}

FULL = {
    "name": "FarmSMS", "pitch": "Sell by text.", "target_user": "Smallholder farmers",
    "objectives": ["Farmers sell without a middleman"],
    "requirements": {"functional": [{"id": "FR1", "text": "Order by SMS"}], "non_functional": [{"id": "NFR1", "text": "Works offline"}]},
    "stories": [{"id": "US1", "as_a": "farmer", "i_want": "to text a crop", "so_that": "I get a price", "acceptance": ["Reply within 5 s"]}],
    "architecture": {"summary": "SMS gateway plus a small API", "components": ["gateway", "api"]},
    "stack": {"frontend": "none", "backend": "FastAPI", "data": "SQLite", "ai": ""},
    "database": [{"table": "orders", "fields": ["id", "crop"]}],
    "api": [{"method": "POST", "path": "/sms", "purpose": "receive an order"}],
    "milestones": [{"title": "SMS flow", "hours": 6}], "testing": {"strategy": "pytest for the API"},
    "features": [{"title": "SMS orders", "priority": "must"}],
}


def _session(c):
    return c.post("/projects", json={"description": "Help farmers sell directly to buyers", "hours": 24}, headers=AUTH).json()["id"]


def _keys(checks, ok=False):
    return {c["key"] for c in checks if c["ok"] is ok}


def test_a_complete_plan_passes_every_check():
    checks = spec.validate_plan(Plan(**FULL), 24)
    assert all(c["ok"] for c in checks), [c for c in checks if not c["ok"]]


def test_missing_parts_block_or_warn_as_planned():
    p = dict(FULL, stories=[{"id": "US1", "acceptance": []}], database=[], api=[], testing={}, requirements={"functional": [{"text": "x"}]},
             milestones=[{"title": "all", "hours": 99}])
    checks = spec.validate_plan(Plan(**p), 24)
    blocking, warnings = spec.failed(checks)
    assert {c["key"] for c in blocking} == {"stories", "milestones"}
    assert {c["key"] for c in warnings} == {"non_functional", "database", "api", "testing"}
    # database and API are only required when the stack has storage or a backend
    p = dict(FULL, database=[], api=[], stack={"frontend": "static page", "backend": "", "data": "", "ai": ""})
    assert {"database", "api"} <= _keys(spec.validate_plan(Plan(**p), 24), ok=True)


def test_older_plans_never_block_but_still_ask_for_confirmation():
    legacy = Plan(name="Old", pitch="p", target_user="u", milestones=[{"title": "m", "hours": 2}], stack={"frontend": "x"})
    assert spec.is_legacy(legacy)
    blocking, warnings = spec.failed(spec.validate_plan(legacy, 24))
    assert not blocking and warnings


def test_approval_gate_freeze_and_new_version():
    with TestClient(app) as c:
        pid = _session(c)
        # a half-written specification is blocked and cannot be forced through
        half = dict(FULL, stories=[])
        pipeline.add_plan_version(pid, Plan(**half), "council")
        r = c.post(f"/projects/{pid}/approve", json={"force": True}, headers=AUTH)
        assert r.status_code == 400 and "User stories" in r.json()["detail"]
        st = c.get(f"/projects/{pid}", headers=AUTH).json()
        assert any(x["key"] == "stories" and not x["ok"] and x["blocking"] for x in st["checks"]) and st["frozen"] is False

        # a complete one with a gap needs "approve anyway"
        gap = dict(FULL, testing={})
        pipeline.add_plan_version(pid, Plan(**gap), "chat")
        r = c.post(f"/projects/{pid}/approve", headers=AUTH)
        assert r.status_code == 400 and "Approve anyway" in r.json()["detail"]
        ok = c.post(f"/projects/{pid}/approve", json={"force": True}, headers=AUTH).json()
        d1 = Path(ok["build_dir"])
        assert d1.exists() and d1.name.endswith(pid[:6])
        st = c.get(f"/projects/{pid}", headers=AUTH).json()
        assert st["frozen"] is True and st["project"]["status"] == "approved"
        row = db.one("SELECT frozen, spec_hash, forced FROM plan_versions WHERE project_id=? AND version=?", (pid, ok["version"]))
        assert row["frozen"] == 1 and len(row["spec_hash"]) == 16 and row["forced"] == 1
        assert c.post(f"/projects/{pid}/plan/chat", json={"message": "x"}, headers=AUTH).status_code == 400  # locked

        # a new version keeps the frozen one, becomes editable, and builds into its own folder
        st = c.post(f"/projects/{pid}/plan/unfreeze", headers=AUTH).json()
        assert st["project"]["status"] == "planned" and st["frozen"] is False and st["project"]["build_dir"] is None
        assert db.one("SELECT frozen FROM plan_versions WHERE project_id=? AND version=?", (pid, ok["version"]))["frozen"] == 1
        pipeline.add_plan_version(pid, Plan(**FULL), "chat")
        ok2 = c.post(f"/projects/{pid}/approve", headers=AUTH).json()
        assert Path(ok2["build_dir"]) != d1 and Path(ok2["build_dir"]).name.endswith(f"-v{ok2['version']}") and d1.exists()
        assert c.post(f"/projects/{pid}/plan/unfreeze", headers=AUTH).status_code == 200


def test_unfreeze_needs_an_approved_plan():
    with TestClient(app) as c:
        pid = _session(c)
        assert c.post(f"/projects/{pid}/plan/unfreeze", headers=AUTH).status_code == 400


def test_section_mapping_and_downstream_sections():
    assert spec.sections_for_paths(["/stack/backend", "/api/0/path", "/features/1"]) == ["architecture", "api", "requirements"]
    assert spec.affected_sections(["architecture"]) == ["database", "api", "milestones", "testing", "file_tree"]
    assert spec.affected_sections(["requirements", "architecture"]) == ["stories", "database", "api", "milestones", "testing", "file_tree"]
    assert spec.affected_sections(["testing"]) == []


def test_plain_strings_are_accepted_where_objects_are_asked_for():
    p = Plan.model_validate({"name": "x", "pitch": "y", "requirements": {"functional": ["Order by SMS"], "non_functional": ["Fast", "Secure"]},
                             "stories": ["As a farmer I text"], "database": ["orders"], "api": ["POST /sms"], "features": ["SMS"],
                             "milestones": ["Build"]})
    assert [r.id for r in p.requirements.non_functional] == ["NFR1", "NFR2"] and p.requirements.functional[0].id == "FR1"
    assert p.stories[0].id == "US1" and p.database[0].table == "orders" and p.features[0].title == "SMS"
