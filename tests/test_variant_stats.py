"""Per-variant performance (LR-15).

A campaign total cannot pick a winner: "12 replies" is not comparable with
anything. These tests pin the properties that make the per-variant report worth
reading — every rate comes from that arm's own denominator, an arm that never
sent reports nulls instead of zeros, a thin arm says it is thin, and two runs of
the same data produce byte-identical JSON so the numbers can be diffed.

The fixture mirrors how a real send is recorded: one outbound `messages` row per
send carrying `variant_step_id`, one inbound row for a reply (linked by contact
and time, because the webhook never learns the enrollment), and a `failed` event
carrying the provider's severity for a bounce.
"""
import json
import os

import pytest

from app.db import connect, init_db, new_id, utcnow
from app.main import app

AUTH = {"Authorization": f"Bearer {os.environ.get('API_TOKEN', 'test-token')}"}

# One fixed instant for every seeded row: the endpoint must be reproducible, and
# a wall-clock seed would make "this reply came after that send" flaky.
T0 = "2026-01-01T12:00:00+00:00"
T1 = "2026-01-01T12:05:00+00:00"   # replies
BEFORE = "2026-01-01T11:00:00+00:00"  # a message that predates the send

_CLEAN = {
    "ws": set(), "biz": set(), "contact": set(), "seq": set(),
    "en": set(), "mid": set(), "ev": set(),
}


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

        # Children first: the schema runs with foreign_keys ON.
        wipe("events", "id", _CLEAN["ev"])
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


# ------------------------------------------------------------------- seeding


def _workspace(conn):
    ws = new_id()
    conn.execute(
        """INSERT INTO workspaces (id, name, slug, physical_address, created_at)
           VALUES (?,?,?,?,?)""",
        (ws, "Variant Stats Co", f"variant-stats-{ws[:10]}", "100 Main St, Lowell, OH 45744", T0),
    )
    _CLEAN["ws"].add(ws)
    return ws


def _sequence(conn, ws):
    seq = new_id()
    conn.execute(
        """INSERT INTO sequences (id, workspace_id, name, status, send_window, created_at)
           VALUES (?,?,?,'active',NULL,?)""",
        (seq, ws, "Winner Test", T0),
    )
    _CLEAN["seq"].add(seq)
    return seq


def _step(conn, seq, order, subject, *, variant_of=None, weight=None):
    sid = new_id()
    conn.execute(
        """INSERT INTO sequence_steps (id, sequence_id, step_order, channel, delay_days,
                                       subject_template, body_template, variant_of,
                                       variant_weight, created_at)
           VALUES (?,?,?,'email',0,?,'body',?,?,?)""",
        (sid, seq, order, subject, variant_of, weight, T0),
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
           VALUES (?,?,?,?,'active',1,?,?)""",
        (en, seq, bid, cid, T0, T0),
    )
    _CLEAN["en"].add(en)
    return en


def _outbound(conn, ws, en, bid, cid, *, variant_id, provider_status="accepted", step_order=1):
    provider_id = f"<{new_id()}@mail.example.com>"
    mid = new_id()
    conn.execute(
        """INSERT INTO messages (id, workspace_id, enrollment_id, contact_id, business_id,
                                 direction, step_order, from_email, to_email, subject, body,
                                 provider_id, provider_status, variant_step_id, sent_at, created_at)
           VALUES (?,?,?,?,?,'outbound',?,?,?,?,?,?,?,?,?,?)""",
        (mid, ws, en, cid, bid, step_order, "info@example.com", "owner@example.com",
         "Subject", "body", provider_id, provider_status, variant_id, T0, T0),
    )
    _CLEAN["mid"].add(provider_id)
    return mid, provider_id


def _reply(conn, ws, bid, cid, *, when=T1):
    mid = f"<{new_id()}@example.com>"
    conn.execute(
        """INSERT INTO messages (id, workspace_id, contact_id, business_id, direction,
                                 from_email, to_email, subject, body, provider_id,
                                 received_at, created_at)
           VALUES (?,?,?,?,'inbound',?,?,?,?,?,?,?)""",
        (new_id(), ws, cid, bid, "owner@example.com", "info@example.com",
         f"Re: {mid}", "Interested - call me", mid, when, when),
    )
    return mid


def _bounce(conn, provider_id, *, severity="permanent"):
    ev = new_id()
    conn.execute(
        """INSERT INTO events (id, message_id, type, payload, event_key, created_at)
           VALUES (?,?,'failed',?,?,?)""",
        (ev, provider_id, json.dumps({"severity": severity, "reason": "mailbox does not exist"}),
         new_id(), T1),
    )
    _CLEAN["ev"].add(ev)
    return ev


def _arm(conn, ws, seq, variant_id, sends, *, replies=0, bounces=0, soft=0):
    """`sends` outbound messages on one arm, then replies and bounces among them."""
    made = []
    for i in range(sends):
        bid, cid = _contact(conn, ws, i)
        en = _enroll(conn, seq, bid, cid)
        mid, provider_id = _outbound(conn, ws, en, bid, cid, variant_id=variant_id)
        made.append((mid, provider_id, bid, cid))
    for mid, provider_id, bid, cid in made[:replies]:
        _reply(conn, ws, bid, cid)
    hard = made[:bounces]
    for _, provider_id, _, _ in hard:
        _bounce(conn, provider_id)
    soft_rows = made[bounces:bounces + soft]
    for _, provider_id, _, _ in soft_rows:
        _bounce(conn, provider_id, severity="temporary")
    return made


def _ab_sequence(conn, ws):
    seq = _sequence(conn, ws)
    control = _step(conn, seq, 1, "Quick question about {{business_name}}")
    variant = _step(conn, seq, 1, "{{business_name}} - one idea for you", variant_of=control)
    return seq, control, variant


# --------------------------------------------------------------------- tests


def test_each_arm_reports_its_own_arithmetic(client):
    """The whole point: 6/40 and 8/20, not 14/60 twice."""
    conn = connect()
    try:
        ws = _workspace(conn)
        seq, control, variant = _ab_sequence(conn, ws)
        _arm(conn, ws, seq, control, sends=40, replies=6, bounces=1, soft=1)
        _arm(conn, ws, seq, variant, sends=20, replies=8, bounces=1)
        conn.commit()
    finally:
        conn.close()

    r = client.get(f"/api/sequences/{seq}/variants")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["sequence_id"] == seq
    assert body["min_sample"] == 30

    arms = {a["variant_step_id"]: a for a in body["variants"]}
    assert set(arms) == {control, variant}

    c, v = arms[control], arms[variant]
    assert (c["arm"], c["sent"], c["replies"], c["bounces"]) == ("control", 40, 6, 1)
    assert c["reply_rate"] == pytest.approx(0.15)
    assert c["bounce_rate"] == pytest.approx(0.025)

    assert (v["arm"], v["sent"], v["replies"], v["bounces"]) == ("variant", 20, 8, 1)
    assert v["reply_rate"] == pytest.approx(0.4)
    assert v["bounce_rate"] == pytest.approx(0.05)

    # The aggregate is 14/60 = 0.2333. If either arm drifted to that, the
    # denominator is being taken from the campaign instead of the arm.
    assert c["reply_rate"] != pytest.approx(14 / 60)
    assert v["reply_rate"] != pytest.approx(14 / 60)
    assert v["reply_rate"] > c["reply_rate"]

    # The soft bounce on the control arm is a retry, not a loss.
    assert c["bounces"] == 1

    # The subject is carried so an operator can tell the arms apart.
    assert c["subject"] == "Quick question about {{business_name}}"
    assert v["subject"] == "{{business_name}} - one idea for you"
    assert arms[control]["variant_of"] is None
    assert arms[variant]["variant_of"] == control


def test_zero_send_variant_is_null_not_zero(client):
    """A brand-new arm has no rate. Reporting 0% would look like a failure."""
    conn = connect()
    try:
        ws = _workspace(conn)
        seq, control, variant = _ab_sequence(conn, ws)
        _arm(conn, ws, seq, control, sends=4, replies=1)
        conn.commit()
    finally:
        conn.close()

    r = client.get(f"/api/sequences/{seq}/variants")
    assert r.status_code == 200, r.text
    arms = {a["variant_step_id"]: a for a in r.json()["variants"]}

    empty = arms[variant]
    assert empty["sent"] == 0
    assert empty["replies"] == 0
    assert empty["bounces"] == 0
    assert empty["reply_rate"] is None
    assert empty["bounce_rate"] is None
    assert empty["sample_size"] == "none"
    assert "null" in empty["warning"]

    # The arm that did send still gets a real rate from its own denominator.
    assert arms[control]["reply_rate"] == pytest.approx(0.25)


def test_thin_arm_is_flagged_and_the_floor_is_adjustable(client):
    """Below the floor the rate is reported but labelled: no rate is not evidence."""
    conn = connect()
    try:
        ws = _workspace(conn)
        seq, control, variant = _ab_sequence(conn, ws)
        _arm(conn, ws, seq, control, sends=40, replies=2)
        _arm(conn, ws, seq, variant, sends=5, replies=2)
        conn.commit()
    finally:
        conn.close()

    arms = {a["variant_step_id"]: a for a in client.get(f"/api/sequences/{seq}/variants").json()["variants"]}
    assert arms[control]["sample_size"] == "ok"
    assert arms[control]["warning"] is None
    assert arms[variant]["sample_size"] == "low"
    assert "5 sends" in arms[variant]["warning"]
    assert "30" in arms[variant]["warning"]
    # Flagged, not hidden: the number is still there.
    assert arms[variant]["reply_rate"] == pytest.approx(0.4)

    # The floor is configurable per request.
    lower = client.get(f"/api/sequences/{seq}/variants", params={"min_sample": 5}).json()
    assert lower["min_sample"] == 5
    thin = {a["variant_step_id"]: a for a in lower["variants"]}[variant]
    assert thin["sample_size"] == "ok"
    assert thin["warning"] is None


def test_reply_before_the_send_does_not_count(client):
    """Attribution is by contact and time: an older inbound is not an answer."""
    conn = connect()
    try:
        ws = _workspace(conn)
        seq, control, variant = _ab_sequence(conn, ws)
        made = _arm(conn, ws, seq, control, sends=3, replies=1)
        # The same contact had written to us before we ever mailed them.
        _, _, bid, cid = made[1]
        _reply(conn, ws, bid, cid, when=BEFORE)
        conn.commit()
    finally:
        conn.close()

    arms = {a["variant_step_id"]: a for a in client.get(f"/api/sequences/{seq}/variants").json()["variants"]}
    assert arms[control]["sent"] == 3
    assert arms[control]["replies"] == 1


def test_refused_handoff_is_not_a_send(client):
    """A message the provider refused never reached an inbox, so it cannot reply."""
    conn = connect()
    try:
        ws = _workspace(conn)
        seq, control, variant = _ab_sequence(conn, ws)
        _arm(conn, ws, seq, control, sends=4, replies=1)
        for i in range(2):
            bid, cid = _contact(conn, ws, 100 + i)
            en = _enroll(conn, seq, bid, cid)
            _outbound(conn, ws, en, bid, cid, variant_id=control, provider_status="failed")
        conn.commit()
    finally:
        conn.close()

    arms = {a["variant_step_id"]: a for a in client.get(f"/api/sequences/{seq}/variants").json()["variants"]}
    assert arms[control]["sent"] == 4
    assert arms[control]["reply_rate"] == pytest.approx(0.25)


def test_sequence_without_variants_reports_no_arms(client):
    """A single-copy sequence has nothing to compare; do not invent one arm."""
    conn = connect()
    try:
        ws = _workspace(conn)
        seq = _sequence(conn, ws)
        _step(conn, seq, 1, "Only copy")
        conn.commit()
    finally:
        conn.close()

    body = client.get(f"/api/sequences/{seq}/variants").json()
    assert body["variants"] == []


def test_unknown_sequence_is_404(client):
    r = client.get(f"/api/sequences/{new_id()}/variants")
    assert r.status_code == 404


def test_response_is_byte_stable_between_runs(client):
    """Same data twice must diff clean: no timestamps, no dict-order drift."""
    conn = connect()
    try:
        ws = _workspace(conn)
        seq, control, variant = _ab_sequence(conn, ws)
        _arm(conn, ws, seq, control, sends=31, replies=3, bounces=1)
        _arm(conn, ws, seq, variant, sends=9, replies=1)
        conn.commit()
    finally:
        conn.close()

    first = client.get(f"/api/sequences/{seq}/variants")
    second = client.get(f"/api/sequences/{seq}/variants")
    assert first.status_code == second.status_code == 200
    assert first.text == second.text
    # Control arm first, variants after it.
    arms = first.json()["variants"]
    assert [a["arm"] for a in arms] == ["control", "variant"]
    assert [a["step_order"] for a in arms] == [1, 1]


def test_response_requires_auth():
    from fastapi.testclient import TestClient

    anonymous = TestClient(app)
    assert anonymous.get(f"/api/sequences/{new_id()}/variants").status_code in (401, 403)
