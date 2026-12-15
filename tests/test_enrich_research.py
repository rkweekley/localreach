"""Enrichment research: find a prospect's contacts WITHOUT registering a client.

kind='enrich' is the second job of the research queue. It must store website /
phone / email on the prospect and a contact row, and must NOT register the
prospect as a workspace client or create "leads for it" (that is the client
research path, and confusing the two polluted production once already).
"""
from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

from app.db import connect, init_db, new_id
from app.main import app

AUTH = {"Authorization": f"Bearer {os.environ['API_TOKEN']}"}
c = TestClient(app, headers=AUTH)


@pytest.fixture(scope="module", autouse=True)
def _schema() -> None:
    init_db()


SLUG = "enrich-co"
NAME = "Fairview Church"


@pytest.fixture(scope="module")
def ws():
    rid = c.post("/api/workspaces", json={
        "name": "Enrich Co", "slug": SLUG, "physical_address": "1 Main St, Beverly OH",
    }).json()["id"]
    yield rid
    conn = connect()
    try:
        conn.execute("DELETE FROM client_leads WHERE workspace_id = ?", (rid,))
        conn.execute("DELETE FROM workspace_clients WHERE workspace_id = ?", (rid,))
        conn.execute("DELETE FROM research_leads WHERE workspace_id = ?", (rid,))
        conn.execute("DELETE FROM research_queue WHERE workspace_id = ?", (rid,))
        conn.execute("DELETE FROM contacts WHERE business_id IN (SELECT id FROM businesses WHERE name = ?)", (NAME,))
        conn.execute("DELETE FROM businesses WHERE name = ?", (NAME,))
        conn.execute("DELETE FROM workspaces WHERE id = ?", (rid,))
        conn.commit()
    finally:
        conn.close()


def _make_business():
    conn = connect()
    try:
        bid = new_id()
        conn.execute(
            "INSERT INTO businesses (id, name, city, state, source, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (bid, NAME, "Beverly", "OH", "osm", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
        )
        conn.commit()
        return bid
    finally:
        conn.close()


def test_enrich_stores_contacts_without_registering_a_client(ws):
    bid = _make_business()

    r = c.post("/api/research/queue", json={"workspace_id": ws, "kind": "enrich", "business_id": bid})
    assert r.status_code == 200, r.text
    item = r.json()["item"]
    assert item["kind"] == "enrich"
    assert item["business_id"] == bid
    # the worker sees a parsed payload with the search terms
    assert item["payload"]["name"] == NAME

    got = c.post("/api/research/queue/claim", json={"workspace_id": ws, "limit": 5}).json()
    assert got["claimed"][0]["id"] == item["id"]

    profile = {
        "business_name": NAME,
        "website": "https://fairviewchurch.org",
        "domain": "fairviewchurch.org",
        "phone": "+17405550142",
        "email": "office@fairviewchurch.org",
        "contact_name": "Pastor Jim",
        "contact_role": "Pastor",
        "found": True,
        "evidence": "https://fairviewchurch.org/contact",
        "notes": "found on their site",
    }
    r = c.post(f"/api/research/queue/{item['id']}/complete", json={"status": "done", "profile": profile})
    assert r.status_code == 200, r.text
    assert r.json()["item"]["status"] == "done"

    conn = connect()
    try:
        biz = conn.execute(
            "SELECT website, domain, phone FROM businesses WHERE id = ?", (bid,)
        ).fetchone()
        assert biz["website"] == "https://fairviewchurch.org"
        assert biz["domain"] == "fairviewchurch.org"
        assert biz["phone"] == "+17405550142"

        contact = conn.execute(
            "SELECT email, phone, full_name, title FROM contacts WHERE business_id = ?", (bid,)
        ).fetchone()
        assert contact["email"] == "office@fairviewchurch.org"
        assert contact["phone"] == "+17405550142"
        assert contact["full_name"] == "Pastor Jim"
        assert contact["title"] == "Pastor"

        # the two things the client path does that enrich must NOT do:
        clients = conn.execute(
            "SELECT count(*) n FROM workspace_clients WHERE workspace_id = ?", (ws,)
        ).fetchone()["n"]
        assert clients == 0
        leads = conn.execute(
            "SELECT count(*) n FROM research_leads WHERE workspace_id = ?", (ws,)
        ).fetchone()["n"]
        assert leads == 0
    finally:
        conn.close()
