"""Winner promotion (LR-16).

Resquared-style tools advertise "automatic winners". The honest version has to
answer three questions that a percentage alone cannot:

  * is there enough data to compare two arms at all?
  * is the gap bigger than the noise we promised to tolerate?
  * can we prove, later, why an arm was retired — with the numbers that did it?

These tests pin the answers: below the floor nothing happens and the miss is
recorded with its reason, a real lead retires the loser without deleting it,
a tie is not a winner, and running the check twice does not re-promote or
re-log. The decision is written to `sequence_decisions` (both arms, both
thresholds, JSON detail) and announced in `activities`, which is where a
campaign owner actually looks.

The fixture seeds sends exactly like `test_variant_stats.py`: one outbound
`messages` row per send carrying `variant_step_id`, one inbound row per reply,
because attribution has to survive the same way in both features.
"""
import os

import pytest

from app import schedule
from app.db import connect, init_db, new_id, utcnow
from app.main import app

AUTH = {"Authorization": f"Bearer {os.environ.get('API_TOKEN', 'test-token')}"}

# Fixed instants: a wall-clock seed would make "this reply came after that send"
# flaky, and the decision's detail JSON is compared between runs.
T0 = "2026-01-01T12:00:00+00:00"
T1 = "2026-01-01T12:05:00+00:00"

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
            marks = ", ".join("?" * len(values))
            conn.execute(f"DELETE FROM {table} WHERE {column} IN ({marks})", values)

        # Children first: the schema runs with foreign_keys ON. `activities` and
        # `sequence_decisions` both point at rows cleaned up below them.
        wipe("events", "id", _CLEAN["ev"])
        wipe("messages", "workspace_id", _CLEAN["ws"])
        wipe("activities", "workspace_id", _CLEAN["ws"])
        wipe("sequence_decisions", "workspace_id", _CLEAN["ws"])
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
        (ws, "Promotion Co", f"promotion-{ws[:10]}", "100 Main St, Lowell, OH 45744", T0),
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


def _step(conn, seq, order, subject, *, variant_of=None):
    sid = new_id()
    conn.execute(
        """INSERT INTO sequence_steps (id, sequence_id, step_order, channel, delay_days,
                                       subject_template, body_template, variant_of,
                                       variant_weight, created_at)
           VALUES (?,?,?,'email',0,?,'body',?,NULL,?)""",
        (sid, seq, order, subject, variant_of, T0),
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


def _outbound(conn, ws, en, bid, cid, *, variant_id):
    provider_id = f"<{new_id()}@mail.example.com>"
    mid = new_id()
    conn.execute(
        """INSERT INTO messages (id, workspace_id, enrollment_id, contact_id, business_id,
                                 direction, step_order, from_email, to_email, subject, body,
                                 provider_id, provider_status, variant_step_id, sent_at, created_at)
           VALUES (?,?,?,?,?,'outbound',1,?,?,?,?,?,'accepted',?,?,?)""",
        (mid, ws, en, cid, bid, "info@example.com", "owner@example.com",
         "Subject", "body", provider_id, variant_id, T0, T0),
    )
    _CLEAN["mid"].add(provider_id)
    return mid, provider_id


def _reply(conn, ws, bid, cid):
    mid = f"<{new_id()}@example.com>"
    conn.execute(
        """INSERT INTO messages (id, workspace_id, contact_id, business_id, direction,
                                 from_email, to_email, subject, body, provider_id,
                                 received_at, created_at)
           VALUES (?,?,?,?,'inbound',?,?,?,?,?,?,?)""",
        (new_id(), ws, cid, bid, "owner@example.com", "info@example.com",
         f"Re: {mid}", "Interested - call me", mid, T1, T1),
    )
    return mid


def _arm(conn, ws, seq, variant_id, sends, *, replies=0):
    made = []
    for i in range(sends):
        bid, cid = _contact(conn, ws, i)
        en = _enroll(conn, seq, bid, cid)
        _outbound(conn, ws, en, bid, cid, variant_id=variant_id)
        made.append((bid, cid))
    for bid, cid in made[:replies]:
        _reply(conn, ws, bid, cid)
    return made


def _ab_sequence(conn, ws):
    seq = _sequence(conn, ws)
    control = _step(conn, seq, 1, "Quick question about {{business_name}}")
    variant = _step(conn, seq, 1, "{{business_name}} - one idea for you", variant_of=control)
    return seq, control, variant


def _decisions(conn, seq):
    return list(conn.execute(
        """SELECT * FROM sequence_decisions WHERE sequence_id = ?
            ORDER BY created_at, id""",
        (seq,),
    ))


def _activities(conn, seq):
    """The promotion notes written by this sequence's test, found by workspace.

    Activity rows carry no sequence id (they are notes on a business), and the
    fixture gives every test its own workspace, so the workspace is the scope
    that cannot pick up a neighbouring test's decision note.
    """
    ws = conn.execute(
        "SELECT workspace_id FROM sequences WHERE id = ?", (seq,)
    ).fetchone()["workspace_id"]
    return list(conn.execute(
        """SELECT * FROM activities
            WHERE workspace_id = ? AND kind = 'status'
              AND body LIKE '%Promoted the A/B winner%'
            ORDER BY created_at, id""",
        (ws,),
    ))


def _active(conn, step_id):
    return conn.execute(
        "SELECT is_active FROM sequence_steps WHERE id = ?", (step_id,)
    ).fetchone()["is_active"]


def _seed(conn, *, control, variant):
    """`control` / `variant` are (sends, replies) pairs on a fresh A/B sequence."""
    ws = _workspace(conn)
    seq, control_id, variant_id = _ab_sequence(conn, ws)
    _arm(conn, ws, seq, control_id, control[0], replies=control[1])
    _arm(conn, ws, seq, variant_id, variant[0], replies=variant[1])
    conn.commit()
    return ws, seq, control_id, variant_id


# --------------------------------------------------------------------- tests


def test_not_enough_data_records_no_decision_and_changes_nothing(client):
    """10 sends an arm is noise. Say so, write it down, retire nothing."""
    conn = connect()
    try:
        ws, seq, control, variant = _seed(conn, control=(10, 1), variant=(10, 5))
        acts_before = len(_activities(conn, seq))
    finally:
        conn.close()

    r = client.post(f"/api/sequences/{seq}/promote")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["min_sample"] == 30          # the configured floor, not the fixture's
    assert body["min_lift"] == pytest.approx(0.05)
    assert body["promoted"] == 0 and body["no_decision"] == 1
    assert len(body["decisions"]) == 1

    d = body["decisions"][0]
    assert d["decision"] == "no_decision"
    assert d["reason"] == "insufficient_sample"
    assert d["logged"] is True
    assert "floor is 30" in d["explanation"]
    assert d["winner"] is None and d["loser"] is None

    conn = connect()
    try:
        rows = _decisions(conn, seq)
        assert len(rows) == 1
        assert rows[0]["decision"] == "no_decision"
        assert rows[0]["reason"] == "insufficient_sample"
        assert rows[0]["min_sample"] == 30
        assert rows[0]["winner_step_id"] is None
        # Nothing was retired and nothing was announced.
        assert _active(conn, control) == 1
        assert _active(conn, variant) == 1
        assert len(_activities(conn, seq)) == acts_before
    finally:
        conn.close()


def test_clear_winner_is_promoted_and_the_loser_is_retired_not_deleted(client):
    """40 sends at 10% against 40 at 30%: a 20-point lead clears a 5-point bar."""
    conn = connect()
    try:
        ws, seq, control, variant = _seed(conn, control=(40, 4), variant=(40, 12))
        acts_before = len(_activities(conn, seq))
    finally:
        conn.close()

    r = client.post(f"/api/sequences/{seq}/promote")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["promoted"] == 1 and body["no_decision"] == 0 and body["noop"] == 0

    d = body["decisions"][0]
    assert d["decision"] == "promoted" and d["reason"] == "promoted"
    assert d["winner"]["variant_step_id"] == variant
    assert d["loser"]["variant_step_id"] == control
    assert d["winner"]["sent"] == 40 and d["winner"]["replies"] == 12
    assert d["loser"]["sent"] == 40 and d["loser"]["replies"] == 4
    assert d["lift"] == pytest.approx(0.2)
    assert d["logged"] is True and d["activity_id"]

    conn = connect()
    try:
        # Deactivated, not deleted: the loser's row and every message naming it
        # are still there, which is what makes the report able to explain itself.
        assert _active(conn, variant) == 1
        assert _active(conn, control) == 0
        assert conn.execute(
            "SELECT 1 FROM sequence_steps WHERE id = ?", (control,)
        ).fetchone()
        assert conn.execute(
            "SELECT COUNT(*) AS n FROM messages WHERE variant_step_id = ?", (control,)
        ).fetchone()["n"] == 40

        rows = _decisions(conn, seq)
        assert len(rows) == 1
        row = rows[0]
        assert row["decision"] == "promoted"
        assert row["winner_step_id"] == variant and row["loser_step_id"] == control
        assert row["min_sample"] == 30 and row["min_lift"] == pytest.approx(0.05)
        detail = row["detail"]
        # Both arms, both thresholds and the lift are frozen into the row, so the
        # decision can be re-checked after the messages age out.
        for needle in ('"sent":40', '"replies":12', '"replies":4',
                       '"reply_rate":0.3', '"reply_rate":0.1', '"lift":0.2',
                       '"min_sample":30', '"min_lift":0.05',
                       f'"{variant}"', f'"{control}"'):
            assert needle in detail

        # The announcement carries the numbers that justified it, because
        # "we promoted the winner" without numbers is unfalsifiable.
        acts = _activities(conn, seq)
        assert len(acts) == acts_before + 1
        note = acts[-1]
        assert note["kind"] == "status"
        assert note["id"] == d["activity_id"]
        assert "40/40" not in note["body"]       # no campaign-wide totals
        assert "12/40" in note["body"] and "4/40" in note["body"]
        assert "30.0%" in note["body"] and "10.0%" in note["body"]
        assert "20.0 points" in note["body"]
        assert "5.0-point bar" in note["body"]
        assert "30-send floor" in note["body"]
        assert "deactivated, not deleted" in note["body"]
    finally:
        conn.close()

    # And the retired arm is not drawn again: a lead reaching this family is
    # re-drawn among the arms that are still live.
    conn = connect()
    try:
        drawn = set()
        for i in range(20):
            bid, cid = _contact(conn, ws, 100 + i)
            en = _enroll(conn, seq, bid, cid)
            step = schedule.choose_step(conn, en, seq, 1)
            drawn.add(step["id"])
        assert drawn == {variant}
    finally:
        conn.close()


def test_tie_is_not_a_winner(client):
    """Same rate on both arms: there is nothing to prefer, so nothing moves."""
    conn = connect()
    try:
        ws, seq, control, variant = _seed(conn, control=(30, 6), variant=(30, 6))
    finally:
        conn.close()

    r = client.post(f"/api/sequences/{seq}/promote")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["no_decision"] == 1 and body["promoted"] == 0
    d = body["decisions"][0]
    assert d["decision"] == "no_decision" and d["reason"] == "tie"
    assert d["winner"] is None and d["loser"] is None

    conn = connect()
    try:
        assert _active(conn, control) == 1 and _active(conn, variant) == 1
        assert len(_activities(conn, seq)) == 0
        assert [r["reason"] for r in _decisions(conn, seq)] == ["tie"]
    finally:
        conn.close()


def test_lift_below_the_bar_is_recorded_not_promoted(client):
    """0.200 vs 0.225 is a real lead but a 2.5-point one: noise, not a decision."""
    conn = connect()
    try:
        ws, seq, control, variant = _seed(conn, control=(40, 8), variant=(40, 9))
    finally:
        conn.close()

    r = client.post(f"/api/sequences/{seq}/promote")
    assert r.status_code == 200, r.text
    d = r.json()["decisions"][0]
    assert d["decision"] == "no_decision"
    assert d["reason"] == "lift_below_bar"
    assert d["lift"] == pytest.approx(0.025)
    assert "5.0" in d["explanation"]

    conn = connect()
    try:
        assert _active(conn, variant) == 1
        assert _decisions(conn, seq)[0]["reason"] == "lift_below_bar"
    finally:
        conn.close()


def test_thresholds_are_configurable_per_call(client):
    """The same numbers clear a 1-point bar and a 10-send floor."""
    conn = connect()
    try:
        ws, seq, control, variant = _seed(conn, control=(12, 3), variant=(12, 4))
    finally:
        conn.close()

    r = client.post(f"/api/sequences/{seq}/promote?min_sample=10&min_lift=0.01")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["min_sample"] == 10 and body["min_lift"] == pytest.approx(0.01)
    assert body["promoted"] == 1
    assert body["decisions"][0]["winner"]["variant_step_id"] == variant


def test_raising_the_floor_turns_a_winner_into_no_decision(client):
    """The bar is a policy knob: 40 sends wins by default, 50 is not enough."""
    conn = connect()
    try:
        ws, seq, control, variant = _seed(conn, control=(40, 4), variant=(40, 12))
    finally:
        conn.close()

    r = client.post(f"/api/sequences/{seq}/promote?min_sample=50")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["promoted"] == 0
    assert body["decisions"][0]["reason"] == "insufficient_sample"

    conn = connect()
    try:
        assert _active(conn, control) == 1 and _active(conn, variant) == 1
    finally:
        conn.close()


def test_running_twice_does_not_promote_or_log_twice(client):
    """Idempotency: one promotion, one decision row, one activity, no re-retire."""
    conn = connect()
    try:
        ws, seq, control, variant = _seed(conn, control=(40, 4), variant=(40, 12))
        acts_before = len(_activities(conn, seq))
    finally:
        conn.close()

    first = client.post(f"/api/sequences/{seq}/promote")
    assert first.status_code == 200, first.text
    assert first.json()["promoted"] == 1
    activity_id = first.json()["decisions"][0]["activity_id"]

    second = client.post(f"/api/sequences/{seq}/promote")
    assert second.status_code == 200, second.text
    body = second.json()
    assert body["promoted"] == 0 and body["noop"] == 1 and body["no_decision"] == 0
    assert body["decisions"][0]["reason"] == "already_promoted"
    assert body["decisions"][0]["logged"] is False
    assert body["decisions"][0]["activity_id"] is None

    third = client.post(f"/api/sequences/{seq}/promote")
    assert third.status_code == 200, third.text
    assert third.json()["noop"] == 1

    conn = connect()
    try:
        assert len(_decisions(conn, seq)) == 1
        acts = _activities(conn, seq)
        assert len(acts) == acts_before + 1
        assert acts[-1]["id"] == activity_id
        # Still exactly one retired arm, and the winner still in play.
        assert _active(conn, control) == 0 and _active(conn, variant) == 1
        retired = conn.execute(
            "SELECT COUNT(*) AS n FROM sequence_steps WHERE sequence_id = ? AND is_active = 0",
            (seq,),
        ).fetchone()["n"]
        assert retired == 1
    finally:
        conn.close()


def test_identical_no_decision_is_not_relogged(client):
    """A repeated miss is the same miss; re-logging it would bury the record."""
    conn = connect()
    try:
        ws, seq, control, variant = _seed(conn, control=(10, 1), variant=(10, 5))
    finally:
        conn.close()

    assert client.post(f"/api/sequences/{seq}/promote").json()["decisions"][0]["logged"] is True
    again = client.post(f"/api/sequences/{seq}/promote").json()
    assert again["decisions"][0]["logged"] is False
    assert again["no_decision"] == 1

    conn = connect()
    try:
        assert len(_decisions(conn, seq)) == 1
    finally:
        conn.close()


def test_unknown_sequence_is_404(client):
    r = client.post(f"/api/sequences/{new_id()}/promote")
    assert r.status_code == 404
    assert r.json()["detail"] == "sequence not found"


def test_sequence_without_variants_is_not_an_arm(client):
    """One step, no split: nothing to compare, so nothing is decided or logged."""
    conn = connect()
    try:
        ws = _workspace(conn)
        seq = _sequence(conn, ws)
        only = _step(conn, seq, 1, "Quick question about {{business_name}}")
        _arm(conn, ws, seq, only, 40, replies=8)
        conn.commit()
    finally:
        conn.close()

    r = client.post(f"/api/sequences/{seq}/promote")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["decisions"] == [] and body["promoted"] == 0

    conn = connect()
    try:
        assert _active(conn, only) == 1
        assert _decisions(conn, seq) == []
    finally:
        conn.close()
