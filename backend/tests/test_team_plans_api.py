"""Shared plans over HTTP: routes, status codes, and that the whole flow works through the real FastAPI app."""
import uuid

from .test_team_plans import _team, conn  # noqa: F401  (conn is a fixture)


def test_plan_flow_over_http(conn):  # noqa: F811
    from fastapi.testclient import TestClient
    from app.team import main
    from app.team.auth import current_user
    from app.team.db import get_conn
    ws, (owner, bob) = _team(conn, "owner", "bob")
    who = {"id": owner}
    main.app.dependency_overrides[current_user] = lambda: {"id": who["id"], "email": None}
    main.app.dependency_overrides[get_conn] = lambda: conn
    try:
        c = TestClient(main.app)
        body = {"project_ref": "proj-1", "name": "Souq", "version": 2, "summary": "s", "plan": {"name": "Souq", "features": []}}
        r = c.post(f"/team/workspaces/{ws}/plans", json=body)
        assert r.status_code == 200 and r.json()["existing"] is False
        pid = r.json()["id"]
        assert [p["id"] for p in c.get(f"/team/workspaces/{ws}/plans").json()] == [pid]

        who["id"] = bob
        got = c.get(f"/team/plans/{pid}").json()
        assert got["plan"]["name"] == "Souq" and got["notes"] == [] and got["is_owner"] is False
        n = c.post(f"/team/plans/{pid}/notes", json={"path": "/features", "text": "cost?"})
        assert n.status_code == 200 and n.json()["mine"] is True
        nid = n.json()["id"]
        assert c.patch(f"/team/notes/{nid}", json={"text": "cost per order?"}).json()["text"] == "cost per order?"
        assert c.post(f"/team/plans/{pid}/notes", json={"path": "features", "text": "x"}).status_code == 422
        assert c.get(f"/team/plans/{pid}/notes/unimported").status_code == 403      # a member, not the owner

        who["id"] = owner
        assert [x["id"] for x in c.get(f"/team/plans/{pid}/notes/unimported").json()] == [nid]
        assert c.post("/team/plans/summary", json={"ids": [pid]}).json() == {pid: {"notes": 1, "new_notes": 1, "status": "open"}}
        assert c.post(f"/team/plans/{pid}/notes/mark-imported", json={"note_ids": [nid]}).json() == {"updated": 1}
        assert c.get(f"/team/plans/{pid}/notes/unimported").json() == []
        assert c.post(f"/team/plans/{pid}/close").status_code == 200

        who["id"] = bob
        assert c.post(f"/team/plans/{pid}/notes", json={"path": "", "text": "late"}).status_code == 409   # closed round

        who["id"] = str(uuid.uuid4())                                  # a stranger
        assert c.get(f"/team/plans/{pid}").status_code == 404

        who["id"] = owner
        too_big = {**body, "version": 3, "plan": {"name": "Souq", "pad": "y" * 1_100_000}}
        assert c.post(f"/team/workspaces/{ws}/plans", json=too_big).status_code == 413   # refused before it is stored
        assert c.delete(f"/team/notes/{nid}").status_code == 200
        assert c.get("/team/plans/not-a-uuid").status_code == 422      # a bad id is a clean 422, not a 500
    finally:
        main.app.dependency_overrides.clear()
