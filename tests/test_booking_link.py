"""LR-13 - a booking link in every campaign send and every reply.

Every competitor closes the loop with a calendar. The rules pinned here:

  * `BOOKING_URL` is optional. Unset means no booking line at all, and a send
    still goes out; nothing breaks.
  * Set, `{{booking_url}}` resolves in a step template, in the AI fallback
    template and in a manual reply.
  * The URL rides as bare text in the plain-text part, so a client that strips
    links still leaves the prospect something to act on.
  * A template that promises a link the config cannot deliver fails loudly when
    validated (`strict=True`) and, at send time, loses the line with a logged
    warning rather than shipping "grab a time here:" with nothing after it.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import ai, config, mailer
from app.db import connect, init_db, new_id, utcnow
from app.main import app

AUTH = {"Authorization": "Bearer " + os.environ.get("API_TOKEN", "test-token")}
BOOKING = "https://book.localreach.test/ryan/30min"
OPERATOR = "ryan@localreach.test"

_TRACK = {"ws": set(), "biz": set(), "seq": set(), "enr": set(), "contact": set()}


@pytest.fixture(autouse=True)
def _schema():
    init_db()
    yield


@pytest.fixture(autouse=True)
def _booking_env():
    """Every test starts with the link unset and the settings cache cold.

    The cache is what makes settings agree across modules, so it has to be
    dropped on both sides of a test that changes an env var.
    """
    os.environ.pop("BOOKING_URL", None)
    config.reset_settings_cache()
    yield
    os.environ.pop("BOOKING_URL", None)
    config.reset_settings_cache()


@pytest.fixture(autouse=True)
def _cleanup():
    yield
    conn = connect()
    try:
        def purge(table, column, ids):
            ids = tuple(ids) or ("",)
            marks = ",".join("?" * len(ids))
            conn.execute(f"DELETE FROM {table} WHERE {column} IN ({marks})", ids)

        purge("messages", "workspace_id", _TRACK["ws"])
        purge("enrollments", "id", _TRACK["enr"])
        purge("sequence_steps", "sequence_id", _TRACK["seq"])
        purge("sequences", "id", _TRACK["seq"])
        purge("contacts", "business_id", _TRACK["biz"])
        purge("businesses", "id", _TRACK["biz"])
        purge("workspaces", "id", _TRACK["ws"])
        conn.commit()
    finally:
        conn.close()
    for bucket in _TRACK.values():
        bucket.clear()


@pytest.fixture
def client():
    return TestClient(app, headers=AUTH)


@pytest.fixture(autouse=True)
def outbox(tmp_path, monkeypatch):
    box = tmp_path / "outbox"
    monkeypatch.setattr(mailer, "_outbox", lambda: box)
    return box


def _set_booking(url: str | None) -> None:
    if url is None:
        os.environ.pop("BOOKING_URL", None)
    else:
        os.environ["BOOKING_URL"] = url
    config.reset_settings_cache()


def _outbox_messages(box: Path) -> list[dict]:
    if not box.exists():
        return []
    return [json.loads(p.read_text()) for p in sorted(box.glob("*.json"))]


def _workspace(client) -> str:
    slug = "book-" + new_id()[:8]
    r = client.post("/api/workspaces", json={
        "name": "Booking Test",
        "slug": slug,
        "physical_address": "9 Operator Way, Lowell, OH 45744",
    })
    assert r.status_code < 300, r.text
    ws = r.json()["id"]
    _TRACK["ws"].add(ws)
    return ws


def _lead_with_step(client, body_template: str) -> str:
    """A workspace, one lead, one due email step that uses `body_template`."""
    ws = _workspace(client)
    biz = new_id()
    contact = new_id()
    seq = new_id()
    now = utcnow()
    due = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    conn = connect()
    try:
        conn.execute(
            "INSERT INTO businesses (id,name,city,state,website,domain,source,created_at,updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (biz, "Acme Roofing", "Lowell", "OH", "https://acme-roofing.test",
             "acme-roofing.test", "manual", now, now),
        )
        conn.execute(
            "INSERT INTO contacts (id,business_id,full_name,email,email_status,is_primary,created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (contact, biz, "Dana Reed", "dana@acme-roofing.test", "verified", 1, now),
        )
        conn.execute(
            "INSERT INTO sequences (id,workspace_id,name,status,send_window,created_at)"
            " VALUES (?,?,?,?,?,?)",
            (seq, ws, "Booking", "active", "always", now),
        )
        conn.execute(
            "INSERT INTO sequence_steps (id,sequence_id,step_order,channel,delay_days,"
            "subject_template,body_template,created_at) VALUES (?,?,?,?,?,?,?,?)",
            (new_id(), seq, 1, "email", 0, "Quick question for {{business_name}}", body_template, now),
        )
        enrollment = new_id()
        conn.execute(
            "INSERT INTO enrollments (id,sequence_id,business_id,contact_id,status,"
            "current_step,next_send_at,created_at) VALUES (?,?,?,?,?,?,?,?)",
            (enrollment, seq, biz, contact, "active", 0, due, now),
        )
        conn.commit()
    finally:
        conn.close()
    _TRACK["enr"].add(enrollment)
    _TRACK["biz"].add(biz)
    _TRACK["seq"].add(seq)
    return ws


def _store_single_message(client, ws: str, body: str = "Yes - what does it cost?") -> str:
    """One inbound reply, for the inbox path."""
    biz = new_id()
    contact = new_id()
    msg = new_id()
    now = utcnow()
    conn = connect()
    try:
        conn.execute(
            "INSERT INTO businesses (id,name,city,state,source,created_at,updated_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (biz, "Acme Roofing", "Lowell", "OH", "manual", now, now),
        )
        conn.execute(
            "INSERT INTO contacts (id,business_id,full_name,email,email_status,created_at)"
            " VALUES (?,?,?,?,?,?)",
            (contact, biz, "Dana Reed", "dana.reply@acme-roofing.test", "verified", now),
        )
        conn.execute(
            """INSERT INTO messages
               (id,workspace_id,business_id,contact_id,direction,from_email,to_email,
                subject,body,provider_id,provider_status,intent,thread_key,received_at,created_at)
               VALUES (?,?,?,?,'inbound',?,?,?,?,?,?,?,?,?,?)""",
            (msg, ws, biz, contact, "dana.reply@acme-roofing.test", OPERATOR,
             "Re: roof estimate", body, "<CAF1@acme-roofing.test>", "received",
             "interested", f"c:{contact}", now, now),
        )
        conn.commit()
    finally:
        conn.close()
    _TRACK["biz"].add(biz)
    return msg


# --- config surface ---------------------------------------------------------


def test_booking_url_is_optional_and_unset_adds_no_line():
    """Unset is a supported configuration, not a degraded one."""
    assert config.get_settings().booking_url == ""
    assert ai.booking_url() == ""
    assert ai.booking_line() == ""
    body = "Hi Dana,\n\nWorth a two-minute call this week?"
    assert ai.ensure_booking(body) == body, "unset must leave the copy untouched"


def test_booking_url_is_normalised_and_a_trailing_slash_never_doubles():
    _set_booking(BOOKING + "/")
    assert config.get_settings().booking_url == BOOKING
    assert ai.booking_line() == f"{ai.BOOKING_LEAD_IN} {BOOKING}"


def test_a_template_that_promises_a_link_fails_loudly_when_unset():
    """Validation is how a template author finds out before a send finds out."""
    tpl = "Hi {{contact_first_name}},\n\nGrab a time: {{booking_url}}"
    with pytest.raises(ai.BookingUrlMissing):
        ai.resolve_booking(tpl, strict=True)
    # The same call in send mode returns copy instead of raising.
    assert "{{booking_url}}" not in ai.resolve_booking(tpl)


# --- template + AI resolution ------------------------------------------------


def test_placeholder_resolves_in_a_step_template_when_set():
    _set_booking(BOOKING)
    tpl = "Hi {{contact_first_name}},\n\n{{booking_url}}\n"
    out = ai.resolve_booking(tpl)
    assert BOOKING in out and "{{booking_url}}" not in out


def test_the_ai_fallback_template_ships_a_booking_line():
    """The model being down must not be the reason a lead cannot self-schedule."""
    _set_booking(BOOKING)
    draft = ai._fallback_email(
        {"offer": "We help roofers get more storm work"},
        {"name": "Acme Roofing", "city": "Lowell"},
        {"full_name": "Dana Reed"},
        "",
        "Ryan",
    )
    assert ai.BOOKING_PLACEHOLDER in draft["body"], "the fallback must ask for the link"
    resolved = ai.ensure_booking(draft["body"])
    assert BOOKING in resolved
    assert "{{booking_url}}" not in resolved


def test_ensure_booking_is_idempotent():
    _set_booking(BOOKING)
    once = ai.ensure_booking("Hi Dana,\n\nWant to talk?")
    assert once.count(BOOKING) == 1
    assert ai.ensure_booking(once).count(BOOKING) == 1


# --- campaign send -----------------------------------------------------------


def test_a_campaign_send_carries_the_link_as_plain_text(client, outbox):
    """An anchor can be stripped; a bare URL survives. This is the send body."""
    _set_booking(BOOKING)
    ws = _lead_with_step(client, "Hi {{contact_first_name}},\n\nWorth a quick call?")

    r = client.post(f"/api/worker/tick?workspace_id={ws}")
    assert r.status_code < 300, r.text
    assert [x["status"] for x in r.json()["results"]] == ["sent"], r.text

    sent = _outbox_messages(outbox)
    assert len(sent) == 1
    body = sent[0]["body"]
    assert BOOKING in body, "the plain-text part must carry the URL itself"
    assert "<a " not in body.lower(), "no HTML anchor: this is the text part"
    assert "{{booking_url}}" not in body


def test_a_send_with_no_link_configured_still_goes_out(client, outbox):
    """The optional config must not turn into an optional send."""
    ws = _lead_with_step(client, "Hi {{contact_first_name}},\n\nWorth a quick call?")

    r = client.post(f"/api/worker/tick?workspace_id={ws}")
    assert r.status_code < 300, r.text
    assert [x["status"] for x in r.json()["results"]] == ["sent"], r.text
    body = _outbox_messages(outbox)[0]["body"]
    assert ai.BOOKING_LEAD_IN not in body
    assert "{{booking_url}}" not in body


def test_a_promising_template_degrades_to_no_line_with_a_warning(client, outbox, caplog):
    """Send time must not raise for a config problem the operator can still fix."""
    tpl = "Hi {{contact_first_name}},\n\nBook here: {{booking_url}}\n\nTalk soon."
    ws = _lead_with_step(client, tpl)

    with caplog.at_level(logging.WARNING, logger="app.ai"):
        r = client.post(f"/api/worker/tick?workspace_id={ws}")

    assert r.status_code < 300, r.text
    assert [x["status"] for x in r.json()["results"]] == ["sent"], r.text
    assert any("BOOKING_URL is not set" in rec.getMessage() for rec in caplog.records), \
        "a dropped booking line must be logged"

    body = _outbox_messages(outbox)[0]["body"]
    assert "{{booking_url}}" not in body
    assert "Book here:" not in body, "the line existed only to carry the link"
    assert "Talk soon." in body, "the rest of the mail is untouched"


# --- manual reply ------------------------------------------------------------


def test_a_manual_reply_carries_the_link_as_plain_text(client, outbox):
    _set_booking(BOOKING)
    ws = _workspace(client)
    msg = _store_single_message(client, ws)

    r = client.post(f"/api/messages/{msg}/reply",
                    json={"body": "Happy to help - when works for you?"})
    assert r.status_code == 200, r.text

    sent = _outbox_messages(outbox)
    assert len(sent) == 1
    body = sent[0]["body"]
    assert BOOKING in body
    assert "<a " not in body.lower()


def test_a_reply_with_no_link_configured_is_unchanged(client, outbox):
    ws = _workspace(client)
    msg = _store_single_message(client, ws)

    r = client.post(f"/api/messages/{msg}/reply", json={"body": "Happy to help."})
    assert r.status_code == 200, r.text
    body = _outbox_messages(outbox)[0]["body"]
    assert ai.BOOKING_LEAD_IN not in body
    assert "{{booking_url}}" not in body
