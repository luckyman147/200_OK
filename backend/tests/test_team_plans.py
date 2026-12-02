"""Shared plans and team notes (server logic). Database tests run in a transaction that is rolled back, so
nothing is left in the real database. They are skipped when DATABASE_URL is not configured or reachable."""
import uuid

import pytest

from app.team import plans, service
from app.team.service import TeamError

PK = "A" * 44


@pytest.fixture
def conn():
    from app.team import db
    try:
        c = db.connect()
    except Exception as e:
        pytest.skip(f"database not available: {e}")
    yield c
    c.rollback()
    c.close()


def _user(conn, email):
    uid = str(uuid.uuid4())
    conn.execute("INSERT INTO auth.users(id, email) VALUES (%s,%s)", (uid, email))
    service.register_device(conn, uid, PK, "fp-" + uid[:8], "pc")
    return uid


def _team(conn, *people):
    """people = names; a 'guest:' or 'admin:' prefix sets the role. The first person owns the workspace."""
    ids = []
    for p in people:
        role, _, name = p.rpartition(":") if ":" in p else ("member", "", p)
        ids.append((_user(conn, f"{name}-p@x.io"), role or "member"))
    ws = service.create_workspace(conn, ids[0][0], "T")["id"]
    for uid, role in ids[1:]:
        inv = service.create_invite(conn, ids[0][0], ws, uid, role)
        service.respond_to_invite(conn, uid, inv["id"], True)
    return ws, [u for u, _ in ids]


def _publish(conn, owner, ws, version=3, name="Souq"):
    return plans.publish(conn, owner, ws, "proj-1", name, version, "a summary", {"name": name, "features": []})


def _kinds(conn, uid):
    return [n["type"] for n in service.list_notifications(conn, uid)]


def test_publish_notifies_members_once_and_is_idempotent(conn):
    ws, (owner, bob, cat) = _team(conn, "owner", "bob", "cat")
    r = _publish(conn, owner, ws)
    assert r["existing"] is False and r["version"] == 3
    for member in (bob, cat):
        got = [n for n in service.list_notifications(conn, member) if n["type"] == "plan_shared"]
        assert len(got) == 1 and got[0]["resource_id"] == r["id"] and got[0]["resource_type"] == "plan"
        assert "shared a plan: Souq (v3)" in got[0]["title"]
    assert "plan_shared" not in _kinds(conn, owner)              # the owner is not told about their own share
    again = _publish(conn, owner, ws)
    assert again["id"] == r["id"] and again["existing"] is True
    assert _kinds(conn, bob).count("plan_shared") == 1           # and nobody is pinged twice


def test_guest_cannot_publish_but_can_read_and_note(conn):
    ws, (owner, guest) = _team(conn, "owner", "guest:gus")
    with pytest.raises(TeamError) as e:
        _publish(conn, guest, ws)
    assert e.value.status == 403
    r = _publish(conn, owner, ws)
    assert plans.get_plan(conn, guest, r["id"])["name"] == "Souq"
    assert plans.add_note(conn, guest, r["id"], "/features", "looks good")["mine"] is True


def test_outsider_gets_404_everywhere(conn):
    ws, (owner, bob) = _team(conn, "owner", "bob")
    eve = _user(conn, "eve-p@x.io")
    r = _publish(conn, owner, ws)
    n = plans.add_note(conn, bob, r["id"], "", "hi")
    calls = [lambda: plans.get_plan(conn, eve, r["id"]), lambda: plans.add_note(conn, eve, r["id"], "", "x"),
             lambda: plans.close_plan(conn, eve, r["id"]), lambda: plans.list_plans(conn, eve, ws),
             lambda: plans.delete_note(conn, eve, n["id"]), lambda: plans.edit_note(conn, eve, n["id"], "x"),
             lambda: _publish(conn, eve, ws)]
    for call in calls:
        with pytest.raises(TeamError) as e:
            call()
        assert e.value.status == 404


def test_publish_rejects_bad_plans_and_stores_nothing(conn):
    ws, (owner,) = _team(conn, "owner")
    cases = [(lambda: plans.publish(conn, owner, ws, "p", "N", 1, "", []), 422),
             (lambda: plans.publish(conn, owner, ws, "p", "N", 1, "", {"name": "N", "pad": "y" * (plans.MAX_PLAN_BYTES + 1)}), 413),
             (lambda: plans.publish(conn, owner, ws, "p", "", 1, "", {"name": "N"}), 422),
             (lambda: plans.publish(conn, owner, ws, "p", "N", 0, "", {"name": "N"}), 422),
             (lambda: plans.publish(conn, owner, ws, "", "N", 1, "", {"name": "N"}), 422)]
    for call, status in cases:
        with pytest.raises(TeamError) as e:
            call()
        assert e.value.status == status
    assert plans.list_plans(conn, owner, ws) == []


def test_notes_validation(conn, monkeypatch):
    ws, (owner, bob) = _team(conn, "owner", "bob")
    pid = _publish(conn, owner, ws)["id"]
    for ok_path in ("/features", "/architecture/summary", ""):
        assert plans.add_note(conn, bob, pid, ok_path, "fine")["path"] == ok_path
    for bad_path in ("features", "/a b", "/" + "x" * 300, "/x\n"):
        with pytest.raises(TeamError) as e:
            plans.add_note(conn, bob, pid, bad_path, "x")
        assert e.value.status == 422
    assert len(plans.add_note(conn, bob, pid, "", "z" * plans.MAX_NOTE_CHARS)["text"]) == 1800
    for bad_text in ("z" * (plans.MAX_NOTE_CHARS + 1), "", "   "):
        with pytest.raises(TeamError) as e:
            plans.add_note(conn, bob, pid, "", bad_text)
        assert e.value.status == 422
    monkeypatch.setattr(plans, "MAX_NOTES", 4)                    # 4 notes exist already: the next one is refused
    with pytest.raises(TeamError) as e:
        plans.add_note(conn, bob, pid, "", "one too many")
    assert e.value.status == 409


def test_note_permissions_and_closing(conn):
    ws, (owner, bob, cat, ada) = _team(conn, "owner", "bob", "cat", "admin:ada")
    pid = _publish(conn, owner, ws)["id"]
    n = plans.add_note(conn, bob, pid, "/features", "first")
    edited = plans.edit_note(conn, bob, n["id"], "edited")
    assert edited["text"] == "edited" and edited["edited_at"] is not None
    with pytest.raises(TeamError) as e:                           # someone else's note is not theirs to edit
        plans.edit_note(conn, cat, n["id"], "hijack")
    assert e.value.status == 404
    with pytest.raises(TeamError) as e:
        plans.delete_note(conn, cat, n["id"])
    assert e.value.status == 404
    plans.delete_note(conn, owner, n["id"])                       # the plan's owner can delete any note
    own = plans.add_note(conn, cat, pid, "", "mine")
    plans.delete_note(conn, cat, own["id"])                       # an author can delete their own
    assert plans.get_plan(conn, owner, pid)["notes"] == []
    with pytest.raises(TeamError) as e:
        plans.close_plan(conn, bob, pid)                          # a plain member cannot close a round
    assert e.value.status == 403
    plans.close_plan(conn, ada, pid)                              # a workspace admin can
    with pytest.raises(TeamError) as e:
        plans.add_note(conn, bob, pid, "", "too late")
    assert e.value.status == 409
    assert plans.get_plan(conn, owner, pid)["status"] == "closed"


def test_owner_is_notified_of_notes_but_not_of_own_notes(conn):
    ws, (owner, bob) = _team(conn, "owner", "bob")
    pid = _publish(conn, owner, ws)["id"]
    plans.add_note(conn, bob, pid, "", "from bob")
    got = [n for n in service.list_notifications(conn, owner) if n["type"] == "plan_note"]
    assert len(got) == 1 and got[0]["resource_id"] == pid and "added a note on Souq" in got[0]["title"]
    plans.add_note(conn, owner, pid, "", "from the owner")
    assert _kinds(conn, owner).count("plan_note") == 1
    assert "plan_note" not in _kinds(conn, bob)


def test_unimported_and_mark_imported_are_owner_only(conn):
    ws, (owner, bob) = _team(conn, "owner", "bob")
    pid = _publish(conn, owner, ws)["id"]
    a = plans.add_note(conn, bob, pid, "/features", "a")
    b = plans.add_note(conn, bob, pid, "", "b")
    got = plans.unimported_notes(conn, owner, pid)
    assert [n["text"] for n in got] == ["a", "b"] and not any(n["imported"] for n in got)
    for call in (lambda: plans.unimported_notes(conn, bob, pid), lambda: plans.mark_imported(conn, bob, pid, [a["id"]])):
        with pytest.raises(TeamError) as e:
            call()
        assert e.value.status == 403                              # a member, but not the plan's owner
    assert plans.mark_imported(conn, owner, pid, [a["id"], b["id"]]) == 2
    assert plans.mark_imported(conn, owner, pid, [a["id"], b["id"]]) == 0   # idempotent
    assert plans.unimported_notes(conn, owner, pid) == []
    assert all(n["imported"] for n in plans.get_plan(conn, owner, pid)["notes"])


def test_list_plans_and_summaries(conn):
    ws, (owner, bob) = _team(conn, "owner", "bob")
    v1, v2 = _publish(conn, owner, ws, version=1)["id"], _publish(conn, owner, ws, version=2)["id"]
    n1 = plans.add_note(conn, bob, v2, "", "one")
    plans.add_note(conn, bob, v2, "/stack", "two")
    plans.mark_imported(conn, owner, v2, [n1["id"]])
    rows = plans.list_plans(conn, bob, ws)
    assert [r["version"] for r in rows] == [2, 1] and rows[0]["notes"] == 2 and rows[1]["notes"] == 0
    assert rows[0]["owner"] == "owner-p@x.io" and rows[0]["project_ref"] == "proj-1"
    assert plans.plan_summaries(conn, owner, [v1, v2]) == {v1: {"notes": 0, "new_notes": 0, "status": "open"},
                                                           v2: {"notes": 2, "new_notes": 1, "status": "open"}}
    assert plans.plan_summaries(conn, bob, [v2]) == {}            # only the owner gets counts
    with pytest.raises(TeamError) as e:
        plans.plan_summaries(conn, owner, [v1] * 51)
    assert e.value.status == 422
    link = conn.execute("SELECT previous_id FROM shared_plans WHERE id=%s", (v2,)).fetchone()["previous_id"]
    assert str(link) == v1                                        # each round remembers the round before it


def test_admins_can_moderate_notes(conn):
    ws, (owner, bob, cat, ada) = _team(conn, "owner", "bob", "cat", "admin:ada")
    pid = _publish(conn, owner, ws)["id"]
    n = plans.add_note(conn, bob, pid, "", "from bob")
    assert plans.get_plan(conn, ada, pid)["can_moderate"] is True
    assert plans.get_plan(conn, owner, pid)["can_moderate"] is True
    assert plans.get_plan(conn, bob, pid)["can_moderate"] is False
    with pytest.raises(TeamError) as e:                                  # a plain member still cannot delete someone else's note
        plans.delete_note(conn, cat, n["id"])
    assert e.value.status == 404
    plans.delete_note(conn, ada, n["id"])                                # a workspace admin can, even if the owner has left
    assert plans.get_plan(conn, owner, pid)["notes"] == []
