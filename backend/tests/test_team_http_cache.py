"""Versioning (ETag / 304) and Server-Timing on the team server's replies. No database needed: a tiny app with the hook."""
import re

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.testclient import TestClient

from app.team import http_cache


def make_app(state):
    app = FastAPI()
    http_cache.install(app)

    @app.get("/team/items")
    def items(request: Request):
        request.state.db_ms = 12.5               # what get_conn records: milliseconds waiting for a connection
        return state["items"]

    @app.get("/team/people")
    def people():
        return [{"email": "a@x.io", "online": True}]

    @app.get("/team/files/1/download")
    def download():
        return Response(b"file bytes", media_type="application/octet-stream")

    @app.get("/team/boom")
    def boom():
        raise HTTPException(404, "nope")

    @app.post("/team/items")
    def create():
        return {"ok": True}

    @app.get("/health")
    def health():
        return {"ok": True}
    return app


def test_get_json_is_tagged_and_the_tag_is_the_hash_of_the_body():
    c = TestClient(make_app({"items": [1, 2, 3]}))
    r = c.get("/team/items")
    assert r.status_code == 200 and r.json() == [1, 2, 3]
    assert r.headers["etag"] == http_cache.etag_of(r.content)
    assert re.fullmatch(r'W/"[0-9a-f]{16}"', r.headers["etag"])


def test_a_matching_tag_gets_304_with_no_body_and_a_changed_answer_gets_a_new_tag():
    state = {"items": [1, 2, 3]}
    c = TestClient(make_app(state))
    tag = c.get("/team/items").headers["etag"]
    same = c.get("/team/items", headers={"If-None-Match": tag})
    assert same.status_code == 304 and same.content == b"" and same.headers["etag"] == tag
    listed = c.get("/team/items", headers={"If-None-Match": f'W/"other", {tag}'})   # a list of tags also matches
    assert listed.status_code == 304
    state["items"] = [1, 2, 3, 4]
    changed = c.get("/team/items", headers={"If-None-Match": tag})
    assert changed.status_code == 200 and changed.json() == [1, 2, 3, 4] and changed.headers["etag"] != tag


def test_server_timing_reports_total_and_connection_wait_on_every_team_reply():
    c = TestClient(make_app({"items": []}))
    r = c.get("/team/items")
    assert re.fullmatch(r"total;dur=\d+(\.\d+)?, db;dur=12\.5", r.headers["server-timing"])
    assert re.fullmatch(r"total;dur=\d+(\.\d+)?, db;dur=0(\.0)?", c.get("/team/people").headers["server-timing"])  # no database use: 0
    assert "server-timing" in c.post("/team/items").headers
    assert "server-timing" in c.get("/team/boom").headers


def test_people_downloads_errors_and_writes_are_never_tagged():
    c = TestClient(make_app({"items": []}))
    for r in (c.get("/team/people"), c.get("/team/files/1/download"), c.get("/team/boom"), c.post("/team/items")):
        assert "etag" not in r.headers
    assert c.get("/team/files/1/download").content == b"file bytes"
    assert c.get("/team/boom").status_code == 404


def test_paths_outside_team_are_left_alone():
    r = TestClient(make_app({"items": []})).get("/health")
    assert r.status_code == 200 and "etag" not in r.headers and "server-timing" not in r.headers
