"""Sequence detail: per-step sent / replies / reply rate (LR-23).

The detail view used to show only the steps and enrollment counts, which gave a
human no way to see which step was actually working. These tests pin the
per-step query: sends come from outbound message rows on enrollments of this
sequence, replies are inbound rows matched to the send they answer (same
contact, at or after the send — the webhook never learns the step), a refused
send is not a send, another sequence's messages never leak in, and a step with
zero sends reports reply_rate None ("not sent yet") instead of 0%.
"""
import os

import pytest

from app.db import connect, init_db, new_id, utcnow
from app.main import app

AUTH = {"Authorization": f"Bearer {os.environ.get('API_TOKEN', 'test-token')}"}

T0 = "2026-01-01T12:00:00+00:00"
T1 = "2026-01-01T12:05:00+00:00"
BEFORE = "2026-01-01T11:00:00+00:00"

_CLEAN = {"ws": set(), "biz": set(), "contact": set(), "seq": set(), "en": set()}


@pytest.fixture(autouse=True)
def _schema():
    init_db()


@pytest.fixture(scope="module", autouse=True)
def _teardown():
    yield
    conn = connect()
    try:
        def wipe(table, column, values):
            values = tuple(values)
            if not values:
                return
            marks = ",".join("?" * len(values))
            conn.execute(f"DELETE FROM {table} WHERE {column} IN ({marks})", values)

        wipe("messages", "workspace_id", _CLEAN["ws"])
        wipe("enrollment_variants", "enrollment_id", _CLEAN["en"])
        wipe("enrollments", "id", _CLEAN["en"])
        wipe("sequence_steps", "sequence_id", _CLEAN["seq"])
        wipe("sequences", "id", _CLEAN["seq"])
        wipe("contacts", "id", _CLEAN["contact"])
        wipe("businesses", "id", _CLEAN["biz"])
        wipe("workspaces", "id", _CLEAN["ws"])
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def client():
    from fastapi.testclient import TestClient

    return TestClient(app, headers=AUTH)


def _workspace(conn):
    ws = new_id()
    conn.execute(
        """INSERT INTO workspaces (id, name, slug, physical_address, created_at)
           VALUES (?,?,?,?,?)""",
        (ws, "Step Counts Co", f"step-counts-{ws[:10]}", "100 Main St, Lowell, OH 45744", T0),
    )
    _CLEAN["ws"].add(ws)
    return ws


def _sequence(conn, ws):
    seq = new_id()
    conn.execute(
        """INSERT INTO sequences (id, workspace_id, name, status, send_window, created_at)
           VALUES (?,?,?,'active',NULL,?)""",
        (seq, ws, "Step Counts Test", T0),
    )
    _CLEAN["seq"].add(seq)
    return seq


def _step(conn, seq, order, *, channel="email", subject=None):
    sid = new_id()
    conn.execute(
        """INSERT INTO sequence_steps (id, sequence_id, step_order, channel, delay_days,
                                       subject_template, body_template, created_at)
           VALUES (?,?,?,?,0,?,'body',?)""",
        (sid, seq, order, channel, subject, T0),
    )
    return sid


def _contact(conn, ws, i):
    tag = new_id()[:6]
    bid = new_id()
    conn.execute(
        """INSERT INTO businesses (id, name, website, domain, source, source_ref,
                                   fetched_at, created_at, updated_at)
           VALUES (?,?,?,?,'manual',?,?,?,?)""",
        (bid, f"Prospect {tag}-{i}", f"https://{tag}-{i}.example.com",
         f"{tag}-{i}.example.com", ws, T0, T0, T0),
    )
    _CLEAN["biz"].add(bid)
    cid = new_id()
    conn.execute(
        """INSERT INTO contacts (id, business_id, email, email_status, email_source,
                                 verified_at, is_primary, created_at)
           VALUES (?,?,?,'verified','website',?,1,?)""",
        (cid, bid, f"owner-{tag}-{i}@example.com", T0, T0),
    )
    _CLEAN["contact"].add(cid)
    return bid, cid


def _enroll(conn, seq, bid, cid):
    en = new_id()
    conn.execute(
        """INSERT INTO enrollments (id, sequence_id, business_id, contact_id, status,
                                    current_step, next_send_at, created_at)
           VALUES (?,?,?,?,'active',0,?,?)""",
        (en, seq, bid, cid, T0, T0),
    )
    _CLEAN["en"].add(en)
    return en


def _outbound(conn, ws, en, bid, cid, *, step_order, provider_status="accepted", variant_id=None):
    mid = new_id()
    conn.execute(
        """INSERT INTO messages (id, workspace_id, enrollment_id, contact_id, business_id,
                                 direction, step_order, from_email, to_email, subject, body,
                                 provider_id, provider_status, variant_step_id, sent_at, created_at)
           VALUES (?,?,?,?,?,'outbound',?,?,?,?,?,?,?,?,?,?)""",
        (mid, ws, en, cid, bid, step_order, "info@example.com", "owner@example.com",
         "Subject", "body", f"<{mid}@mail.example.com>", provider_status, variant_id, T0, T0),
    )
    return mid


def _reply(conn, ws, bid, cid, *, when=T1):
    conn.execute(
        """INSERT INTO messages (id, workspace_id, contact_id, business_id, direction,
                                 from_email, to_email, subject, body, provider_id,
                                 received_at, created_at)
           VALUES (?,?,?,?,'inbound',?,?,?,?,?,?,?)""",
        (new_id(), ws, cid, bid, "owner@example.com", "info@example.com",
         "Re: Subject", "Interested", f"<{new_id()}@example.com>", when, when),
    )


def _detail(client, seq):
    r = client.get(f"/api/sequences/{seq}/detail")
    assert r.status_code == 200, r.text
    return r.json()


def test_per_step_counts_come_from_joined_messages(client):
    """Sent and replies are counted per step, from this sequence's own sends."""
    conn = connect()
    try:
        ws = _workspace(conn)
        seq = _sequence(conn, ws)
        _step(conn, seq, 1, subject="Step one")
        _step(conn, seq, 2, channel="call")
        _step(conn, seq, 3, channel="linkedin", subject="LinkedIn touch")

        # Step 1: 3 accepted sends + 1 failed send (not a send), 1 reply.
        lead1 = _contact(conn, ws, 1)
        lead2 = _contact(conn, ws, 2)
        lead3 = _contact(conn, ws, 3)
        lead4 = _contact(conn, ws, 4)
        for lead in (lead1, lead2, lead3):
            en = _enroll(conn, seq, *lead)
            _outbound(conn, ws, en, *lead, step_order=1)
        en4 = _enroll(conn, seq, *lead4)
        _outbound(conn, ws, en4, *lead4, step_order=1, provider_status="failed")
        _reply(conn, ws, *lead1)

        # Step 3: 2 sends, both replied to.
        for i, lead in enumerate((_contact(conn, ws, 5), _contact(conn, ws, 6))):
            en = _enroll(conn, seq, *lead)
            _outbound(conn, ws, en, *lead, step_order=3)
            _reply(conn, ws, *lead)

        # A different sequence's sends and replies must not leak into this one.
        other = _sequence(conn, ws)
        _step(conn, other, 1, subject="Other step")
        other_lead = _contact(conn, ws, 7)
        other_en = _enroll(conn, other, *other_lead)
        _outbound(conn, ws, other_en, *other_lead, step_order=1)
        _reply(conn, ws, *other_lead)

        # A reply that predates the send does not count as an answer.
        lead8 = _contact(conn, ws, 8)
        en8 = _enroll(conn, seq, *lead8)
        _outbound(conn, ws, en8, *lead8, step_order=3)
        _reply(conn, ws, *lead8, when=BEFORE)
        conn.commit()
    finally:
        conn.close()

    steps = {s["step_order"]: s for s in _detail(client, seq)["steps"]}

    assert steps[1]["sent"] == 3
    assert steps[1]["replies"] == 1
    assert steps[1]["reply_rate"] == pytest.approx(round(1 / 3, 4))

    # Step 2 is a call step with no sends: neutral zero-send state, never 0%.
    assert steps[2]["channel"] == "call"
    assert steps[2]["sent"] == 0
    assert steps[2]["replies"] == 0
    assert steps[2]["reply_rate"] is None

    # Step 3: three accepted sends (one unanswered, one pre-dated reply), 2 replies.
    assert steps[3]["sent"] == 3
    assert steps[3]["replies"] == 2
    assert steps[3]["reply_rate"] == pytest.approx(round(2 / 3, 4))


def test_variant_arm_sends_roll_up_to_their_step_order(client):
    """A/B variants share a step_order; the detail step counts the whole step."""
    conn = connect()
    try:
        ws = _workspace(conn)
        seq = _sequence(conn, ws)
        control = _step(conn, seq, 1, subject="Control")
        variant = _step(conn, seq, 1, subject="Variant")
        # The UNIQUE (sequence_id, step_order, variant_of) allows a sibling row
        # only when its variant_of is distinct, so name the variant as its own arm.
        conn.execute("UPDATE sequence_steps SET variant_of = ? WHERE id = ?", (control, variant))

        lead_a = _contact(conn, ws, 1)
        en_a = _enroll(conn, seq, *lead_a)
        _outbound(conn, ws, en_a, *lead_a, step_order=1, variant_id=control)
        lead_b = _contact(conn, ws, 2)
        en_b = _enroll(conn, seq, *lead_b)
        _outbound(conn, ws, en_b, *lead_b, step_order=1, variant_id=variant)
        _reply(conn, ws, *lead_a)
        conn.commit()
    finally:
        conn.close()

    steps = _detail(client, seq)["steps"]
    base = [s for s in steps if s["step_order"] == 1 and s["subject_template"] == "Control"]
    assert len(base) == 1
    assert base[0]["sent"] == 2
    assert base[0]["replies"] == 1
    assert base[0]["reply_rate"] == pytest.approx(0.5)


def test_detail_404_for_missing_sequence(client):
    r = client.get("/api/sequences/does-not-exist/detail")
    assert r.status_code == 404
