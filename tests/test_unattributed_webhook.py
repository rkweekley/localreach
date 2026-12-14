"""LR-29 - an address no tenant owns must never be filed under the oldest workspace.

With more than one workspace, falling back to `ORDER BY created_at LIMIT 1`
files a stranger's reply, bounce, or complaint under whichever company happened
to onboard first. These tests run the real signed webhooks against a database
that has two workspaces and prove the unmatched address lands in neither.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from app import compliance
from app.db import connect, init_db, new_id
from app.main import app
from app.routes_webhooks import _workspace_for

AUTH = {"Authorization": f"Bearer {os.environ['API_TOKEN']}"}
client = TestClient(app, headers=AUTH)

_CREATED: list[str] = []


def _signed(payload: dict) -> dict:
    ts = str(int(time.time()))
    tok = f"test-token-{new_id()[:8]}"
    sig = hmac.new(
        os.environ["MAILGUN_SIGNING_KEY"].encode(),
        f"{ts}{tok}".encode(),
        hashlib.sha256,
    ).hexdigest()
    return {**payload, "timestamp": ts, "token": tok, "signature": sig}


@pytest.fixture(autouse=True)
def _schema():
    init_db()
    yield
    if _CREATED:
        conn = connect()
        try:
            marks = ",".join("?" * len(_CREATED))
            for stmt in (
                f"DELETE FROM messages WHERE workspace_id IN ({marks})",
                f"DELETE FROM suppressions WHERE workspace_id IN ({marks})",
                f"DELETE FROM workspaces WHERE id IN ({marks})",
            ):
                conn.execute(stmt, tuple(_CREATED))
            conn.commit()
        finally:
            conn.close()
        _CREATED.clear()


def _workspace(name: str) -> str:
    slug = f"unmatched-{uuid.uuid4().hex[:8]}"
    r = client.post("/api/workspaces", json={
        "name": name, "slug": slug, "physical_address": "1 Main St, Lowell, OH 45744",
    })
    assert r.status_code in (200, 201), r.text
    wid = r.json()["id"]
    _CREATED.append(wid)
    return wid


def _messages_for(email: str) -> list[dict]:
    conn = connect()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM messages WHERE from_email = ? OR to_email = ?", (email, email),
        )]
    finally:
        conn.close()


def _suppressions_for(email: str) -> list[dict]:
    conn = connect()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM suppressions WHERE email = ?", (email,),
        )]
    finally:
        conn.close()


def test_workspace_for_returns_none_when_nothing_matches():
    _workspace("First Co")
    _workspace("Second Co")
    email = f"stranger-{uuid.uuid4().hex[:8]}@example.test"

    conn = connect()
    try:
        assert _workspace_for(conn, email) is None
    finally:
        conn.close()


def test_inbound_for_unmatched_sender_is_dropped_and_500_free(caplog):
    first = _workspace("First Co")
    second = _workspace("Second Co")
    sender = f"stranger-{uuid.uuid4().hex[:8]}@example.test"

    with caplog.at_level(logging.WARNING, logger="localreach.webhooks"):
        r = client.post("/webhooks/mailgun/inbound", json=_signed({
            "sender": sender,
            "subject": "Re: hello",
            "stripped-text": "Please unsubscribe me.",
        }))

    # Mailgun must get a 200 so it does not retry a dropped event forever.
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["dropped"] is True
    assert body["reason"] == "unattributed_workspace"
    assert body["sequences_stopped"] == 0
    assert body["suppressed"] is False

    # The event landed in neither workspace (and nowhere else).
    assert _messages_for(sender) == []
    assert _suppressions_for(sender) == []
    for wid in (first, second):
        assert compliance.suppressed(wid, sender) is None
    assert any("unattributed_workspace" in rec.getMessage() or
               "unattributed_workspace" in str(rec.__dict__) for rec in caplog.records)


def test_events_for_unmatched_recipient_skip_tenant_writes():
    first = _workspace("First Co")
    second = _workspace("Second Co")
    recipient = f"stranger-{uuid.uuid4().hex[:8]}@example.test"

    for event, severity in (("failed", "permanent"), ("complained", None), ("unsubscribed", None)):
        item = {
            "event": event,
            "recipient": recipient,
            "timestamp": time.time(),
            "envelope": {"sender": "bounce@mail.acme.test"},
            "message": {"headers": {"message-id": f"<{new_id()}@mail.acme.test>"}},
        }
        if severity:
            item["severity"] = severity
        r = client.post("/webhooks/mailgun/events", json=_signed(item))
        assert r.status_code == 200, r.text
        assert r.json()["handled"] == 1

    assert _suppressions_for(recipient) == []
    for wid in (first, second):
        assert compliance.suppressed(wid, recipient) is None
