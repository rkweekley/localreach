"""LR-27 - API-only surfaces earn SPA views.

Lists, suppressions, campaign scope and AI profiles were reachable only with
curl. These tests pin both halves of the parity: the SPA registers a real view
for each surface, and the mutations those views call exist behind the same
bearer gate as every other API route.
"""
import os
import re
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.db import connect, init_db, new_id, utcnow
from app.main import app

INDEX = Path(__file__).resolve().parents[1] / "app" / "static" / "index.html"
AUTH = {"Authorization": "Bearer " + os.environ.get("API_TOKEN", "test-token")}
_CLEAN = {"ws": set(), "biz": set()}


@pytest.fixture(autouse=True)
def _schema():
    init_db()
    yield


@pytest.fixture(scope="module", autouse=True)
def _teardown():
    yield
    conn = connect()
    try:
        for table in ("list_members", "lists", "suppressions", "ai_profiles"):
            for ws in _CLEAN["ws"]:
                if table == "list_members":
                    conn.execute(
                        "DELETE FROM list_members WHERE list_id IN "
                        "(SELECT id FROM lists WHERE workspace_id=?)", (ws,))
                else:
                    conn.execute(f"DELETE FROM {table} WHERE workspace_id=?", (ws,))
        for ws in _CLEAN["ws"]:
            conn.execute("DELETE FROM workspaces WHERE id=?", (ws,))
        for bid in _CLEAN["biz"]:
            conn.execute("DELETE FROM businesses WHERE id=?", (bid,))
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def client():
    return TestClient(app, headers=AUTH)


def _workspace(client) -> str:
    slug = "parity-" + uuid.uuid4().hex[:8]
    r = client.post("/api/workspaces", json={
        "name": "Parity Test", "slug": slug,
        "physical_address": "9 Operator Way, Lowell, OH 45744",
    })
    assert r.status_code < 300, r.text
    ws = r.json()["id"]
    _CLEAN["ws"].add(ws)
    return ws


def _biz() -> str:
    conn = connect()
    try:
        bid, now = new_id(), utcnow()
        conn.execute(
            """INSERT INTO businesses (id, name, city, state, source, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?)""",
            (bid, "Parity Roofing", "Lowell", "OH", "manual", now, now),
        )
        conn.commit()
    finally:
        conn.close()
    _CLEAN["biz"].add(bid)
    return bid


def test_spa_registers_a_view_for_every_api_only_surface():
    html = INDEX.read_text()
    for view in ("lists", "suppressions", "scope", "profiles"):
        assert f'data-view="{view}"' in html
        assert f'state.view === "{view}"' in html
    assert "async function viewLists(" in html
    assert "async function viewSuppressions(" in html
    assert "async function viewScope(" in html
    assert "async function viewProfiles(" in html
    # The scope editor must drive choices and previews from the server, not a
    # hard-coded copy that can drift from validation.
    assert "/api/discovery/scope-options" in html
    assert "/api/discovery/scope-preview" in html
    assert 'JSON.stringify({scope})' in html
    assert 'method: "PATCH"' in html
    # Suppressions are no longer a read-only modal: create and delete calls.
    assert "async function suppressionsModal(" in html
    assert 'method: "DELETE"' in html


def test_list_membership_and_list_deletion_are_authenticated(client):
    ws = _workspace(client)
    bid = _biz()
    created = client.post("/api/lists", json={
        "workspace_id": ws, "name": "Parity list", "business_ids": [bid],
    })
    assert created.status_code == 200, created.text
    lid = created.json()["id"]
    detail = client.get(f"/api/lists/{lid}")
    assert detail.status_code == 200, detail.text
    assert [m["id"] for m in detail.json()["members"]] == [bid]

    removed = client.delete(f"/api/lists/{lid}/members/{bid}", params={"workspace_id": ws})
    assert removed.status_code == 200, removed.text
    assert removed.json() == {"removed": bid}
    appended = client.post(f"/api/lists/{lid}/members", json=[bid])
    assert appended.status_code == 200 and appended.json() == {"added": 1}

    deleted = client.delete(f"/api/lists/{lid}", params={"workspace_id": ws})
    assert deleted.status_code == 200, deleted.text
    assert deleted.json() == {"deleted": lid}
    assert client.get(f"/api/lists/{lid}").status_code == 404

    anon = TestClient(app)
    assert anon.delete(f"/api/lists/{lid}", params={"workspace_id": ws}).status_code == 401
    assert anon.delete(f"/api/lists/{lid}/members/{bid}", params={"workspace_id": ws}).status_code == 401


def test_suppression_can_be_viewed_added_and_removed(client):
    ws = _workspace(client)
    added = client.post("/api/suppressions", json={
        "workspace_id": ws, "email": "Unsubscribe@Example.test",
        "reason": "unsubscribed", "scope": "workspace", "note": "parity",
    })
    assert added.status_code == 200, added.text
    row = added.json()
    assert row["email"] == "unsubscribe@example.test"
    assert row["reason"] == "unsubscribed"

    listed = client.get("/api/suppressions", params={"workspace_id": ws})
    assert listed.status_code == 200, listed.text
    assert any(r["id"] == row["id"] for r in listed.json())

    deleted = client.delete(f"/api/suppressions/{row['id']}", params={"workspace_id": ws})
    assert deleted.status_code == 200, deleted.text
    assert deleted.json() == {"deleted": row["id"]}
    assert all(r["id"] != row["id"] for r in client.get(
        "/api/suppressions", params={"workspace_id": ws}).json())

    bad = client.post("/api/suppressions", json={"workspace_id": ws, "email": "nope"})
    assert bad.status_code == 422
    anon = TestClient(app)
    assert anon.post("/api/suppressions", json={
        "workspace_id": ws, "email": "x@example.test"}).status_code == 401
    assert anon.delete(f"/api/suppressions/{row['id']}",
                       params={"workspace_id": ws}).status_code == 401


def test_ai_profiles_can_be_listed_and_deleted(client):
    ws = _workspace(client)
    created = client.post("/api/ai-profiles", json={
        "workspace_id": ws, "name": "Parity voice", "offer": "Roofing",
        "icp": "Homeowners", "tone": "plain",
    })
    assert created.status_code == 200, created.text
    pid = created.json()["id"]
    doc = client.post(f"/api/ai-profiles/{pid}/docs", json={
        "kind": "paste", "label": "site copy", "content": "We fix roofs in Ohio.",
    })
    assert doc.status_code == 200, doc.text

    listed = client.get("/api/ai-profiles", params={"workspace_id": ws})
    assert listed.status_code == 200, listed.text
    assert any(p["id"] == pid and p["name"] == "Parity voice" for p in listed.json())

    deleted = client.delete(f"/api/ai-profiles/{pid}")
    assert deleted.status_code == 200, deleted.text
    assert deleted.json() == {"deleted": pid}
    assert client.get(f"/api/ai-profiles/{pid}").status_code == 404
    conn = connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM ai_profile_docs WHERE profile_id=?",
                            (pid,)).fetchone()[0] == 0
    finally:
        conn.close()

    anon = TestClient(app)
    assert anon.get("/api/ai-profiles", params={"workspace_id": ws}).status_code == 401
    assert anon.delete(f"/api/ai-profiles/{pid}").status_code == 401
