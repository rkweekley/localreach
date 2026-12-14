"""LR-11 - the inbox view.

Replies were already received, classified and reachable over the API, but
nothing in the dashboard showed them: reading mail meant leaving the app and
opening a mailbox. These tests pin the four things that make the new view worth
trusting:

  * it is a real seventh view, registered in the nav like the other six;
  * the list is ordered the way a human reads an inbox (newest first) and shows
    contact, business, intent and received time;
  * the intent and unread filters mean exactly what the chips say, and are
    written into the URL so a narrowed inbox can be linked to;
  * opening a reply shows the full body and the message it answered.

Plus the one write the view performs: marking a reply read, which must be
idempotent and must never be possible on a sent message.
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
        ws_ids = tuple(_CLEAN["ws"]) or ("",)
        biz_ids = tuple(_CLEAN["biz"]) or ("",)
        marks = ",".join("?" * len(ws_ids))
        bmarks = ",".join("?" * len(biz_ids))
        for stmt in [
            f"DELETE FROM messages WHERE workspace_id IN ({marks})",
            f"DELETE FROM workspace_businesses WHERE workspace_id IN ({marks})",
            f"DELETE FROM workspaces WHERE id IN ({marks})",
        ]:
            conn.execute(stmt, ws_ids)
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


def _workspace(client) -> str:
    """A real workspace through the real route - the inbox is scoped by it."""
    slug = "inbox-" + uuid.uuid4().hex[:8]
    r = client.post("/api/workspaces", json={
        "name": "Inbox Test",
        "slug": slug,
        "physical_address": "9 Operator Way, Lowell, OH 45744",
    })
    assert r.status_code < 300, r.text
    ws = r.json()["id"]
    _CLEAN["ws"].add(ws)
    return ws


def _biz(name="Acme Roofing"):
    conn = connect()
    try:
        bid, now = new_id(), utcnow()
        conn.execute(
            """INSERT INTO businesses (id, name, city, state, source, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?)""",
            (bid, name, "Lowell", "OH", "manual", now, now),
        )
        conn.commit()
    finally:
        conn.close()
    _CLEAN["biz"].add(bid)
    return bid


def _seed(ws: str, messages: list[dict], biz: str | None = None,
          contact: str | None = None) -> dict:
    """One business + contact in this workspace, then the given messages.

    Returns the message ids keyed by label so a test can name the row it means
    instead of comparing opaque ids.
    """
    biz = biz or _biz()
    now = utcnow()
    contact_id = contact or ("con_" + uuid.uuid4().hex[:8])
    ids = {}
    conn = connect()
    try:
        if not contact:
            conn.execute(
                """INSERT INTO contacts (id, business_id, full_name, title, email, created_at)
                   VALUES (?,?,?,?,?,?)""",
                (contact_id, biz, "Dana Reed", "Owner",
                 f"dana.{contact_id}@acmeroofing.test", now),
            )
        for spec in messages:
            mid = spec.get("id") or ("msg_" + uuid.uuid4().hex[:8])
            ids[spec.get("label", mid)] = mid
            conn.execute(
                """INSERT INTO messages
                   (id, workspace_id, business_id, contact_id, direction, from_email,
                    to_email, subject, body, provider_id, provider_status, intent,
                    thread_key, in_reply_to, received_at, read_at, sent_at, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    mid, ws, biz, contact_id,
                    spec.get("direction", "inbound"),
                    spec.get("from_email", "dana@acmeroofing.test"),
                    spec.get("to_email", "ryan@localreach.test"),
                    spec.get("subject", "Re: quick question"),
                    spec.get("body", "Yes - call me."),
                    spec.get("provider_id"),
                    spec.get("provider_status", "received"),
                    spec.get("intent"),
                    spec.get("thread_key", "c:" + contact_id),
                    spec.get("in_reply_to"),
                    spec.get("received_at"),
                    spec.get("read_at"),
                    spec.get("sent_at"),
                    spec.get("created_at", now),
                ),
            )
        conn.commit()
    finally:
        conn.close()
    return ids


def test_inbox_is_reachable_from_the_nav_and_new_views_join_it():
    html = INDEX.read_text()
    nav = re.search(r'<nav class="nav" id="nav">(.*?)</nav>', html, re.S)
    assert nav, "nav block not found - the rail markup changed"
    views = re.findall(r'data-view="([a-z]+)"', nav.group(1))
    assert views == ["overview", "inbox", "leads", "research", "sequences", "outbox",
                     "voice", "report", "lists", "suppressions", "scope", "profiles"], views
    # Registered the same way as the other views: a nav button, a render branch,
    # and membership in the VIEWS list the router falls through.
    assert 'id="navInbox"' in nav.group(1)
    assert 'state.view === "inbox"' in html
    assert "await viewInbox(v)" in html
    assert 'const VIEWS = ["overview", "inbox"' in html


def test_replies_are_listed_newest_first_with_who_and_what(client):
    ws = _workspace(client)
    ids = _seed(ws, [
        {"label": "old", "intent": "interested", "received_at": "2026-12-01T10:00:00Z"},
        {"label": "new", "intent": "not_interested", "received_at": "2026-12-08T10:00:00Z"},
        {"label": "mid", "intent": "question", "received_at": "2026-12-05T10:00:00Z"},
        # A sent message must never appear: the inbox is replies, not outbox.
        {"label": "sent", "direction": "outbound", "created_at": "2026-12-09T10:00:00Z"},
    ])
    r = client.get(f"/api/inbox?workspace_id={ws}")
    assert r.status_code == 200, r.text
    d = r.json()
    assert [m["id"] for m in d["results"]] == [ids["new"], ids["mid"], ids["old"]]
    first = d["results"][0]
    assert first["business_name"] == "Acme Roofing"
    assert first["contact_name"] == "Dana Reed"
    assert first["from_email"] == "dana@acmeroofing.test"
    assert first["intent"] == "not_interested"
    assert first["received_at"] == "2026-12-08T10:00:00Z"
    assert first["preview"], "the list needs a snippet to be scannable"
    assert d["total"] == 3 and d["unread"] == 3


def test_intent_and_unread_filters_are_exact_and_compose(client):
    ws = _workspace(client)
    ids = _seed(ws, [
        {"label": "hot", "intent": "interested", "received_at": "2026-12-02T10:00:00Z"},
        {"label": "hot_read", "intent": "interested", "received_at": "2026-12-03T10:00:00Z",
         "read_at": "2026-12-04T10:00:00Z"},
        {"label": "cold", "intent": "not_interested", "received_at": "2026-12-05T10:00:00Z"},
        {"label": "bare", "intent": None, "received_at": "2026-12-06T10:00:00Z"},
    ])

    d = client.get(f"/api/inbox?workspace_id={ws}&intent=interested").json()
    assert [m["id"] for m in d["results"]] == [ids["hot_read"], ids["hot"]]
    assert d["count"] == 2

    d = client.get(f"/api/inbox?workspace_id={ws}&unread=true").json()
    assert {m["id"] for m in d["results"]} == {ids["hot"], ids["cold"], ids["bare"]}
    assert all(m["read_at"] is None for m in d["results"])

    # The filters compose: the second narrows the first, it does not replace it.
    d = client.get(f"/api/inbox?workspace_id={ws}&intent=interested&unread=true").json()
    assert [m["id"] for m in d["results"]] == [ids["hot"]]

    # An intent the classifier never produced is a filter, not an error.
    r = client.get(f"/api/inbox?workspace_id={ws}&intent=unsubscribe")
    assert r.status_code == 200 and r.json()["results"] == []

    # Facets describe the whole inbox, so the chips stay honest while the list
    # underneath is narrowed by a filter.
    d = client.get(f"/api/inbox?workspace_id={ws}&intent=interested").json()
    facets = {f["intent"]: f["n"] for f in d["intents"]}
    assert facets == {"interested": 2, "not_interested": 1, "unclassified": 1}
    assert d["total"] == 4 and d["unread"] == 3


def test_filters_are_reflected_in_the_url():
    html = INDEX.read_text()
    # The chips write into the query string...
    assert 'p.set("intent", state.inbox.intent)' in html
    assert 'p.set("unread", "1")' in html
    # ...and a cold load reads them back, so a link to "unread, interested
    # replies" opens that exact view instead of the default one.
    assert "new URLSearchParams(location.search)" in html
    assert "state.inbox.intent = u.intent" in html
    assert "state.inbox.unread = u.unread" in html


def test_opening_a_reply_shows_the_body_and_the_message_it_answered(client):
    ws = _workspace(client)
    ids = _seed(ws, [
        {
            "label": "out", "direction": "outbound", "subject": "Roof repair in Lowell?",
            "body": "Hi Dana - are you still the owner?",
            "provider_id": "<abc123@mailgun.test>", "provider_status": "delivered",
            "sent_at": "2026-12-01T09:00:00Z", "created_at": "2026-12-01T09:00:00Z",
        },
        {
            "label": "reply", "subject": "Re: Roof repair in Lowell?",
            "body": "Yes - we need two roofs done before the snow.\nCall me at 740-555-0101.",
            "in_reply_to": "<abc123@mailgun.test>", "intent": "interested",
            "received_at": "2026-12-02T11:00:00Z",
        },
    ])
    r = client.get(f"/api/inbox/{ids['reply']}")
    assert r.status_code == 200, r.text
    d = r.json()
    # The full body, not the 160-char preview the list carries.
    assert d["body"].endswith("740-555-0101.")
    assert d["subject"] == "Re: Roof repair in Lowell?"
    assert d["business_name"] == "Acme Roofing"
    assert d["parent"], "the reply's original outbound should be attached"
    assert d["parent"]["id"] == ids["out"]
    assert d["parent"]["subject"] == "Roof repair in Lowell?"
    assert d["parent"]["body"] == "Hi Dana - are you still the owner?"


def test_a_reply_with_no_matching_original_still_opens(client):
    """Mail can arrive from outside the tool; the view must not 500 or invent."""
    ws = _workspace(client)
    ids = _seed(ws, [{"label": "orphan", "intent": "question", "thread_key": "m:orphan"}])
    r = client.get(f"/api/inbox/{ids['orphan']}")
    assert r.status_code == 200, r.text
    assert r.json()["parent"] is None


def test_marking_read_is_idempotent_and_only_applies_to_replies(client):
    ws = _workspace(client)
    ids = _seed(ws, [
        {"label": "reply", "intent": "interested", "received_at": "2026-12-02T10:00:00Z"},
        {"label": "sent", "direction": "outbound", "created_at": "2026-12-02T10:00:00Z"},
    ])
    r = client.post(f"/api/inbox/{ids['reply']}/read")
    assert r.status_code == 200, r.text
    first = r.json()["read_at"]
    assert first, "opening a reply must record a timestamp"

    # Re-opening must not move the clock: "when was this read" has one answer.
    r = client.post(f"/api/inbox/{ids['reply']}/read")
    assert r.status_code == 200 and r.json()["read_at"] == first

    # The unread filter now agrees with the write.
    d = client.get(f"/api/inbox?workspace_id={ws}&unread=true").json()
    assert ids["reply"] not in [m["id"] for m in d["results"]]
    assert d["unread"] == 0
    assert d["total"] == 1, "a sent message is never part of the inbox"

    # A sent message is not a reply and is not addressable as one.
    assert client.post(f"/api/inbox/{ids['sent']}/read").status_code == 404
    assert client.get(f"/api/inbox/{ids['sent']}").status_code == 404


def test_empty_inbox_says_what_to_do_next():
    html = INDEX.read_text()
    empty = re.search(r"function inboxEmpty\(\).*?\n}\n", html, re.S)
    assert empty, "the inbox needs its own empty state"
    body = empty.group(0)
    # "No data" is not an answer. The copy has to name the path to a first
    # reply and offer the buttons that start it.
    assert "No replies yet" in body
    assert "import a lead" in body.lower()
    assert "sequence" in body.lower()
    assert 'data-go="leads"' in body and 'data-go="sequences"' in body
    # A filtered empty list must say it is the filter, or the operator concludes
    # that a reply they know about has vanished.
    assert "Clear filter" in body
