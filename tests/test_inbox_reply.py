"""LR-12 - replying in thread from the inbox.

An interested reply that has to be answered from another app is a lead lost to
context switching. These tests pin the reply path end to end:

  * a reply leaves through the same mailer the campaigns use, carrying
    `In-Reply-To` and `References` taken from the stored inbound message;
  * the reply is stored as an outbound row on the same `thread_key`, so the
    conversation renders in order and the detail view can show the answer;
  * `check_send` still decides - a suppressed contact, a paused/disabled
    sending domain and the daily cap each block the reply with the same reason
    vocabulary a campaign send would use;
  * `DRY_RUN=1` writes the message to the outbox and calls no provider.

The outbox is redirected at `mailer._outbox` so a test run never drops mail
files into the repo, and the assertions read those files as the recipient's
provider would see them.
"""
import json
import os
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import compliance, mailer
from app.db import connect, init_db, new_id, utcnow
from app.main import app

AUTH = {"Authorization": "Bearer " + os.environ.get("API_TOKEN", "test-token")}

# A workspace-local operator mailbox. The pool is empty in tests, so the sender
# stays pinned to this domain and no `sending_domains` rule exists for it.
OPERATOR = "ryan@localreach.test"
CUSTOMER = "dana@acmeroofing.test"
OUR_MSG_ID = "<seq-1@localreach.test>"
THEIR_MSG_ID = "<CAF1@acmeroofing.test>"

_CLEAN = {"ws": set(), "biz": set(), "domain": set()}


@pytest.fixture(autouse=True)
def _schema():
    init_db()
    yield


@pytest.fixture(scope="module", autouse=True)
def _teardown():
    yield
    conn = connect()
    try:
        ws_ids = tuple(_CLEAN["ws"]) or ("",)
        biz_ids = tuple(_CLEAN["biz"]) or ("",)
        marks = ",".join("?" * len(ws_ids))
        bmarks = ",".join("?" * len(biz_ids))
        for stmt in [
            f"DELETE FROM messages WHERE workspace_id IN ({marks})",
            f"DELETE FROM suppressions WHERE workspace_id IN ({marks})",
            f"DELETE FROM workspace_businesses WHERE workspace_id IN ({marks})",
            f"DELETE FROM workspaces WHERE id IN ({marks})",
        ]:
            conn.execute(stmt, ws_ids)
        for dom in _CLEAN["domain"]:
            conn.execute("DELETE FROM sending_domains WHERE domain = ?", (dom,))
        for stmt in [
            f"DELETE FROM contacts WHERE business_id IN ({bmarks})",
            f"DELETE FROM businesses WHERE id IN ({bmarks})",
        ]:
            conn.execute(stmt, biz_ids)
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def client():
    return TestClient(app, headers=AUTH)


@pytest.fixture(autouse=True)
def outbox(tmp_path, monkeypatch):
    """Point the dry-run outbox at a temp dir and hand back its path."""
    box = tmp_path / "outbox"
    monkeypatch.setattr(mailer, "_outbox", lambda: box)
    return box


def _workspace(client, cap: int = 40) -> str:
    slug = "reply-" + uuid.uuid4().hex[:8]
    r = client.post("/api/workspaces", json={
        "name": "Reply Test",
        "slug": slug,
        "physical_address": "9 Operator Way, Lowell, OH 45744",
    })
    assert r.status_code < 300, r.text
    ws = r.json()["id"]
    _CLEAN["ws"].add(ws)
    if cap != 40:
        _set_cap(ws, cap)
    return ws


def _set_cap(ws: str, cap: int) -> None:
    conn = connect()
    try:
        conn.execute("UPDATE workspaces SET daily_send_cap = ? WHERE id = ?", (cap, ws))
        conn.commit()
    finally:
        conn.close()


def _seed_inbound(ws: str, email: str | None = None, thread_key: str | None = None,
                  subject: str = "Re: roof estimate", body: str = "Yes - call me.") -> dict:
    """A business, a contact and the reply the operator is about to answer."""
    biz = "biz_" + uuid.uuid4().hex[:8]
    contact = "con_" + uuid.uuid4().hex[:8]
    msg = "msg_" + uuid.uuid4().hex[:8]
    # contacts.email is unique across the whole database, so every seeded
    # conversation gets its own customer address.
    email = email or f"dana.{uuid.uuid4().hex[:8]}@acmeroofing.test"
    now = utcnow()
    key = thread_key or f"c:{contact}"
    conn = connect()
    try:
        conn.execute(
            """INSERT INTO businesses (id, name, city, state, source, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?)""",
            (biz, "Acme Roofing", "Lowell", "OH", "manual", now, now),
        )
        conn.execute(
            """INSERT INTO contacts (id, business_id, full_name, title, email, email_status, created_at)
               VALUES (?,?,?,?,?,?,?)""",
            (contact, biz, "Dana Reed", "Owner", email, "verified", now),
        )
        conn.execute(
            """INSERT INTO messages
               (id, workspace_id, business_id, contact_id, direction, from_email, to_email,
                subject, body, provider_id, provider_status, intent, thread_key,
                in_reply_to, received_at, created_at)
               VALUES (?,?,?,?,'inbound',?,?,?,?,?,?,?,?,?,?,?)""",
            (msg, ws, biz, contact, email, OPERATOR, subject, body,
             THEIR_MSG_ID, "received", "interested", key, OUR_MSG_ID, now, now),
        )
        conn.commit()
    finally:
        conn.close()
    _CLEAN["biz"].add(biz)
    return {"id": msg, "contact": contact, "business": biz, "thread_key": key,
            "email": email}


def _outbox_messages(box: Path) -> list[dict]:
    if not box.exists():
        return []
    return [json.loads(p.read_text()) for p in sorted(box.glob("*.json"))]


def _outbound_rows(ws: str) -> list[dict]:
    conn = connect()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM messages WHERE workspace_id = ? AND direction = 'outbound'",
            (ws,),
        )]
    finally:
        conn.close()


def test_reply_sets_threading_headers_and_stores_outbound(client, outbox):
    """The reply answers the stored message, and the thread reads in order."""
    ws = _workspace(client)
    seeded = _seed_inbound(ws)

    r = client.post(f"/api/messages/{seeded['id']}/reply", json={"body": "Happy to help - what time?"})
    assert r.status_code == 200, r.text

    # One mail left, in the dry-run box, threaded onto the message it answers.
    msgs = _outbox_messages(outbox)
    assert len(msgs) == 1
    sent = msgs[0]
    assert sent["to"] == seeded["email"]
    assert sent["subject"] == "Re: roof estimate"
    assert sent["headers"]["In-Reply-To"] == THEIR_MSG_ID
    assert sent["headers"]["References"] == f"{OUR_MSG_ID} {THEIR_MSG_ID}"
    # The unsubscribe header a campaign send carries rides along: a reply is
    # still commercial mail.
    assert "List-Unsubscribe" in sent["headers"]
    assert "what time?" in sent["body"]

    # Stored as an outbound child of the inbound row's thread.
    rows = _outbound_rows(ws)
    assert len(rows) == 1
    row = rows[0]
    assert row["thread_key"] == seeded["thread_key"]
    assert row["in_reply_to"] == THEIR_MSG_ID
    assert row["contact_id"] == seeded["contact"]
    assert row["provider_status"] == "dry_run"
    assert row["sent_at"]

    # The detail view hands the operator the whole conversation, oldest first.
    detail = client.get(f"/api/inbox/{seeded['id']}")
    assert detail.status_code == 200, detail.text
    thread = detail.json()["thread"]
    assert [m["direction"] for m in thread] == ["inbound", "outbound"]
    assert thread[0]["id"] == seeded["id"]
    assert thread[1]["id"] == row["id"]
    assert thread[1]["subject"] == "Re: roof estimate"


def test_reply_is_blocked_when_the_contact_is_suppressed(client, outbox):
    """`check_send`'s suppression verdict is the reason, not new wording."""
    ws = _workspace(client)
    seeded = _seed_inbound(ws)
    compliance.add_suppression(ws, seeded["email"], "unsubscribed", scope="workspace")

    r = client.post(f"/api/messages/{seeded['id']}/reply", json={"body": "One more thing."})

    assert r.status_code == 409, r.text
    assert r.json()["detail"].startswith("suppressed:")
    assert "unsubscribed" in r.json()["detail"]
    # Nothing was sent and nothing was written: a blocked reply leaves no row
    # pretending a conversation happened.
    assert _outbox_messages(outbox) == []
    assert _outbound_rows(ws) == []


@pytest.fixture
def disabled_domain():
    """A disabled pool domain, removed again when the test ends.

    `sending_domains` is global (no workspace column), so a row left behind
    would block every later reply in this module.
    """
    row = "dom_" + uuid.uuid4().hex[:8]
    conn = connect()
    try:
        conn.execute(
            """INSERT INTO sending_domains
               (id, domain, provider, status, disabled_reason, created_at)
               VALUES (?,?,?,?,?,?)""",
            (row, "localreach.test", "mailgun", "disabled",
             "hard bounce rate over threshold", utcnow()),
        )
        conn.commit()
    finally:
        conn.close()
    _CLEAN["domain"].add("localreach.test")
    yield "localreach.test"
    conn = connect()
    try:
        conn.execute("DELETE FROM sending_domains WHERE id = ?", (row,))
        conn.commit()
    finally:
        conn.close()


def test_reply_is_blocked_when_the_sending_domain_is_disabled(client, outbox, disabled_domain):
    ws = _workspace(client)
    seeded = _seed_inbound(ws)

    r = client.post(f"/api/messages/{seeded['id']}/reply", json={"body": "Still there?"})

    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert detail.startswith("domain_disabled:")
    assert "localreach.test" in detail
    assert "hard bounce rate over threshold" in detail
    assert _outbox_messages(outbox) == []
    assert _outbound_rows(ws) == []


def test_reply_is_blocked_by_the_daily_cap(client, outbox):
    """The cap counts real sends per from-address, replies included."""
    ws = _workspace(client, cap=1)
    seeded = _seed_inbound(ws)

    first = client.post(f"/api/messages/{seeded['id']}/reply", json={"body": "First answer."})
    assert first.status_code == 200, first.text

    second = client.post(f"/api/messages/{seeded['id']}/reply", json={"body": "Second answer."})

    assert second.status_code == 409, second.text
    assert second.json()["detail"].startswith("daily_cap:")
    assert len(_outbox_messages(outbox)) == 1


def test_dry_run_writes_the_message_without_calling_the_provider(client, outbox):
    """DRY_RUN=1: the mail is on disk, the provider never hears about it."""
    ws = _workspace(client)
    seeded = _seed_inbound(ws)

    r = client.post(f"/api/messages/{seeded['id']}/reply", json={"body": "Dry run body."})

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["message"]["provider_status"] == "dry_run"
    assert body["message"]["provider_id"].startswith("dry-")
    files = _outbox_messages(outbox)
    assert len(files) == 1
    assert files[0]["body"].startswith("Dry run body.")
    # No provider id means no accepted-at-Mailgun row: there is nothing to
    # retry, because the provider was never asked to deliver anything.
    assert body["message"]["provider_id"] != files[0].get("provider_id", "")


def test_reply_rejects_an_empty_body_and_a_sent_message(client, outbox):
    ws = _workspace(client)
    seeded = _seed_inbound(ws)

    empty = client.post(f"/api/messages/{seeded['id']}/reply", json={"body": "   "})
    assert empty.status_code == 400, empty.text
    assert _outbox_messages(outbox) == []

    missing = client.post("/api/messages/msg_nope/reply", json={"body": "hello"})
    assert missing.status_code == 404, missing.text

    # Replying to our own outbound row is not a thing: there is nobody to
    # answer, and the route says so rather than mailing ourselves.
    conn = connect()
    try:
        conn.execute(
            """INSERT INTO messages (id, workspace_id, contact_id, direction, from_email,
                    to_email, subject, body, thread_key, sent_at, created_at)
               VALUES (?,?,?,'outbound',?,?,?,?,?,?,?)""",
            (new_id(), ws, seeded["contact"], OPERATOR, CUSTOMER, "Re: roof",
             "our own mail", seeded["thread_key"], utcnow(), utcnow()),
        )
        conn.commit()
        ours = conn.execute(
            "SELECT id FROM messages WHERE workspace_id = ? AND direction = 'outbound'",
            (ws,),
        ).fetchone()["id"]
    finally:
        conn.close()

    on_ours = client.post(f"/api/messages/{ours}/reply", json={"body": "hello"})
    assert on_ours.status_code == 404, on_ours.text
    assert _outbox_messages(outbox) == []


def test_reply_requires_authentication():
    ws = "ws_" + uuid.uuid4().hex[:8]
    anon = TestClient(app)
    r = anon.post(f"/api/messages/{ws}/reply", json={"body": "hello"})
    assert r.status_code == 401, r.text


INDEX = Path(__file__).resolve().parents[1] / "app" / "static" / "index.html"


def test_the_inbox_modal_carries_a_reply_composer_and_the_thread():
    """The API alone is not the feature: an operator answers from the inbox.

    Pins the wiring — the modal posts to the reply route, and the conversation
    the server returns is rendered rather than only the message clicked.
    """
    html = INDEX.read_text()
    assert "/api/messages/" in html and '"/reply"' in html
    assert 'id="rpBody"' in html
    assert "function threadBlock(" in html
    assert "Conversation" in html
