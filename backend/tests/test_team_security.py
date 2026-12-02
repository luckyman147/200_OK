"""Fixes for the automated security review: stale file access after leaving a workspace, owner/admin removal through
the database policy (a signed-in person can call Supabase directly with their own login, so RLS must be as strict as the
API), and a sign-in rate limit that did not lock every user behind Render's proxy out together."""
from pathlib import Path

import httpx
import pytest

from app.team import service
from app.team.service import TeamError

from .test_team_plans import _team, conn  # noqa: F401  (conn is a fixture)

MIGRATION = Path(__file__).resolve().parents[1] / "supabase" / "migrations" / "0004_membership_delete_rules.sql"


# ---- a person who left a workspace loses what was shared with them there -----------------------------------

def test_removed_member_loses_access_to_files(conn):  # noqa: F811
    ws, (owner, bob, cat) = _team(conn, "owner", "bob", "cat")
    shared = service.create_file(conn, owner, ws, "a.txt", 1, None, f"{ws}/s1")
    service.share_file(conn, owner, shared["id"], [bob], None)
    own = service.create_file(conn, cat, ws, "c.txt", 1, None, f"{ws}/s2")        # cat's own upload
    assert service.file_for_download(conn, bob, shared["id"])["path"] == f"{ws}/s1"
    service.remove_member(conn, owner, ws, bob)                                    # bob is removed
    service.remove_member(conn, cat, ws, cat)                                      # cat leaves on their own
    for uid, fid in ((bob, shared["id"]), (cat, own["id"])):
        with pytest.raises(TeamError) as e:
            service.file_for_download(conn, uid, fid)
        assert e.value.status == 404


# ---- the database policy matches the API rules ------------------------------------------------------------

def _delete_as(conn, actor, ws, target):
    """DELETE a membership the way a signed-in client calling Supabase directly would (RLS applies)."""
    conn.execute("SET LOCAL ROLE authenticated")
    conn.execute("SELECT set_config('request.jwt.claim.sub', %s, true)", (actor,))
    try:
        return conn.execute("DELETE FROM memberships WHERE workspace_id=%s AND user_id=%s", (ws, target)).rowcount
    finally:
        conn.execute("RESET ROLE")


def test_membership_delete_policy_matches_the_api_rules(conn):  # noqa: F811
    ws, (owner, ada, dee, bob) = _team(conn, "owner", "admin:ada", "admin:dee", "bob")
    conn.execute(MIGRATION.read_text(encoding="utf-8"))        # applied inside this transaction only; rolled back afterwards
    assert _delete_as(conn, ada, ws, owner) == 0               # an admin cannot remove the owner
    assert _delete_as(conn, owner, ws, owner) == 0             # the owner cannot walk away from their own workspace
    assert _delete_as(conn, ada, ws, dee) == 0                 # an admin cannot remove another admin
    assert _delete_as(conn, bob, ws, ada) == 0                 # a member cannot remove an admin
    assert _delete_as(conn, bob, ws, dee) == 0
    assert _delete_as(conn, ada, ws, bob) == 1                 # an admin can remove a member
    assert _delete_as(conn, owner, ws, dee) == 1               # the owner can remove an admin
    assert _delete_as(conn, ada, ws, ada) == 1                 # and anyone who is not the owner can leave


# ---- the sign-in rate limit -------------------------------------------------------------------------------

def _auth_client(monkeypatch):
    from fastapi.testclient import TestClient
    from app.team import accounts
    from app.team.main import app
    monkeypatch.setenv("SUPABASE_URL", "https://x.supabase.co")
    monkeypatch.setenv("SUPABASE_PUBLISHABLE_KEY", "sb_publishable_test")

    def fake_post(url, json=None, params=None, headers=None, timeout=None):
        if (params or {}).get("grant_type") == "refresh_token":
            return httpx.Response(200, json={"access_token": "AT", "refresh_token": "RT", "expires_in": 3600,
                                             "user": {"id": "u", "email": "a@x.io"}})
        return httpx.Response(400, json={"error_description": "Invalid login credentials"})
    monkeypatch.setattr(accounts.httpx, "post", fake_post)
    accounts._hits.clear()
    return TestClient(app)


def test_many_people_behind_one_proxy_are_not_locked_out_together(monkeypatch):
    c = _auth_client(monkeypatch)
    for i in range(25):   # 25 different people; the proxy reports each one's own address
        r = c.post("/auth/login", json={"email": f"user{i}@x.io", "password": "password123"},
                   headers={"X-Forwarded-For": f"203.0.113.{i}"})
        assert r.status_code == 401, f"person {i} was refused with {r.status_code}"


def test_guessing_one_account_from_many_addresses_is_still_stopped(monkeypatch):
    c = _auth_client(monkeypatch)
    codes = [c.post("/auth/login", json={"email": "victim@x.io", "password": "password123"},
                    headers={"X-Forwarded-For": f"198.51.100.{i}"}).status_code for i in range(12)]
    assert codes[:10] == [401] * 10 and codes[10] == 429


def test_refresh_is_not_blocked_by_failed_logins(monkeypatch):
    c = _auth_client(monkeypatch)
    for _ in range(10):
        c.post("/auth/login", json={"email": "a@x.io", "password": "password123"})
    assert c.post("/auth/login", json={"email": "a@x.io", "password": "password123"}).status_code == 429
    assert c.post("/auth/refresh", json={"refresh_token": "RT"}).status_code == 200
