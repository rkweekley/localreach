"""LR-28 - an existing suppression must not swallow a stronger one.

A workspace-scoped unsubscribe followed by a spam complaint must escalate the
row to global scope: otherwise `compliance.suppressed()` keeps the address
mailable for every other tenant. The note is enriched, never erased.
"""
from __future__ import annotations

import os
import uuid

import pytest
from fastapi.testclient import TestClient

from app import compliance
from app.db import connect, init_db
from app.main import app

AUTH = {"Authorization": f"Bearer {os.environ['API_TOKEN']}"}
client = TestClient(app, headers=AUTH)

_CREATED: list[str] = []


@pytest.fixture(autouse=True)
def _schema():
    init_db()
    yield
    if _CREATED:
        conn = connect()
        try:
            marks = ",".join("?" * len(_CREATED))
            conn.execute(f"DELETE FROM suppressions WHERE workspace_id IN ({marks})", tuple(_CREATED))
            conn.execute(f"DELETE FROM workspaces WHERE id IN ({marks})", tuple(_CREATED))
            conn.commit()
        finally:
            conn.close()
        _CREATED.clear()


def _workspace(slug_prefix: str) -> str:
    slug = f"{slug_prefix}-{uuid.uuid4().hex[:8]}"
    r = client.post("/api/workspaces", json={
        "name": "Scope Co", "slug": slug, "physical_address": "1 Main St, Lowell, OH 45744",
    })
    assert r.status_code in (200, 201), r.text
    wid = r.json()["id"]
    _CREATED.append(wid)
    return wid


def _row(workspace_id: str, email: str):
    conn = connect()
    try:
        return conn.execute(
            "SELECT reason, scope, note FROM suppressions WHERE workspace_id = ? AND email = ?",
            (workspace_id, email.lower()),
        ).fetchone()
    finally:
        conn.close()


def test_global_complaint_escalates_workspace_suppression():
    ws = _workspace("scope-escalate")
    email = f"owner-{uuid.uuid4().hex[:8]}@example.test"

    compliance.add_suppression(ws, email, "unsubscribed", scope="workspace", note="clicked footer")
    compliance.add_suppression(ws, email, "complained", scope="global", note="spam complaint")

    row = _row(ws, email)
    assert row["scope"] == "global"
    assert row["reason"] == "complained"
    assert row["note"] == "spam complaint"


def test_global_complaint_keeps_existing_note_when_new_note_missing():
    ws = _workspace("scope-note")
    email = f"owner-{uuid.uuid4().hex[:8]}@example.test"

    compliance.add_suppression(ws, email, "unsubscribed", scope="workspace", note="clicked footer")
    compliance.add_suppression(ws, email, "complained", scope="global", note=None)

    row = _row(ws, email)
    assert row["scope"] == "global"
    assert row["note"] == "clicked footer"


def test_weaker_scope_does_not_downgrade_global():
    ws = _workspace("scope-downgrade")
    email = f"owner-{uuid.uuid4().hex[:8]}@example.test"

    compliance.add_suppression(ws, email, "complained", scope="global", note="spam complaint")
    compliance.add_suppression(ws, email, "unsubscribed", scope="workspace")

    row = _row(ws, email)
    assert row["scope"] == "global"
    assert row["reason"] == "unsubscribed"
    assert row["note"] == "spam complaint"


def test_escalated_complaint_blocks_other_tenants():
    ws = _workspace("scope-tenant-a")
    other = _workspace("scope-tenant-b")
    email = f"owner-{uuid.uuid4().hex[:8]}@example.test"

    compliance.add_suppression(ws, email, "unsubscribed", scope="workspace")
    assert compliance.suppressed(other, email) is None

    compliance.add_suppression(ws, email, "complained", scope="global")
    assert compliance.suppressed(other, email) == "complained"
