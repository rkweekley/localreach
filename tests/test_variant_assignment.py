"""A/B variant assignment (LR-14).

`sequence_steps.variant_of` shipped with the first schema and nothing read it,
so every enrollment in a campaign got the control copy and a "test" was really
a single-arm send. These tests pin the three properties that make the column
worth having: the draw is stable for a lead, it honours configured weights,
and a step without variants is untouched.
"""
import os
import pytest

from app import routes_campaigns, schedule
from app.db import connect, init_db, new_id, utcnow
from app.main import app

AUTH = {"Authorization": f"Bearer {os.environ.get('API_TOKEN', 'test-token')}"}

_CLEAN = {"ws": set(), "biz": set(), "seq": set(), "en": set()}


@pytest.fixture(autouse=True)
def _schema():
    init_db()


@pytest.fixture(scope="module", autouse=True)
def _teardown():
    yield
    conn = connect()
    try:
        if _CLEAN["en"]:
            marks = ",".join("?" * len(_CLEAN["en"]))
            ids = tuple(_CLEAN["en"])
            conn.execute(f"DELETE FROM enrollment_variants WHERE enrollment_id IN ({marks})", ids)
            conn.execute(f"DELETE FROM messages WHERE enrollment_id IN ({marks})", ids)
            conn.execute(f"DELETE FROM tasks WHERE enrollment_id IN ({marks})", ids)
            conn.execute(f"DELETE FROM enrollments WHERE id IN ({marks})", ids)
        if _CLEAN["seq"]:
            marks = ",".join("?" * len(_CLEAN["seq"]))
            ids = tuple(_CLEAN["seq"])
            conn.execute(f"DELETE FROM sequence_steps WHERE sequence_id IN ({marks})", ids)
            conn.execute(f"DELETE FROM sequences WHERE id IN ({marks})", ids)
        if _CLEAN["biz"]:
            marks = ",".join("?" * len(_CLEAN["biz"]))
            ids = tuple(_CLEAN["biz"])
            conn.execute(f"DELETE FROM contacts WHERE business_id IN ({marks})", ids)
            conn.execute(f"DELETE FROM businesses WHERE id IN ({marks})", ids)
        if _CLEAN["ws"]:
            marks = ",".join("?" * len(_CLEAN["ws"]))
            conn.execute(f"DELETE FROM workspaces WHERE id IN ({marks})", tuple(_CLEAN["ws"]))
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def client():
    from fastapi.testclient import TestClient

    return TestClient(app, headers=AUTH)


# ------------------------------------------------------------------- helpers


def _workspace(client):
    r = client.post(
        "/api/workspaces",
        json={
            "name": "Variant Co",
            "slug": f"variant-{new_id()[:8]}",
            "physical_address": "100 Main St, Lowell, OH 45744",
        },
    )
    assert r.status_code < 300, r.text
    ws = r.json()["id"]
    _CLEAN["ws"].add(ws)
    return ws


def _sequence(conn, ws, name="A/B Outreach"):
    seq = new_id()
    conn.execute(
        """INSERT INTO sequences (id, workspace_id, name, status, send_window, created_at)
           VALUES (?,?,?,'active',NULL,?)""",
        (seq, ws, name, utcnow()),
    )
    _CLEAN["seq"].add(seq)
    return seq


def _step(conn, seq, order, body, *, variant_of=None, weight=None):
    sid = new_id()
    conn.execute(
        """INSERT INTO sequence_steps (id, sequence_id, step_order, channel, delay_days,
                                       subject_template, body_template, variant_of,
                                       variant_weight, created_at)
           VALUES (?,?,?,'email',0,'Subject',?,?,?,?)""",
        (sid, seq, order, body, variant_of, weight, utcnow()),
    )
    return sid


def _contact(conn, ws, i):
    tag = new_id()[:6]
    bid = new_id()
    conn.execute(
        """INSERT INTO businesses (id, name, website, domain, source, source_ref,
                                   fetched_at, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (bid, f"Prospect {tag}-{i}", f"https://{tag}p{i}.example.com", f"{tag}p{i}.example.com",
         "manual", ws, utcnow(), utcnow(), utcnow()),
    )
    cid = new_id()
    conn.execute(
        """INSERT INTO contacts (id, business_id, email, email_status, email_source,
                                 verified_at, is_primary, created_at)
           VALUES (?,?,?,'verified','website',?,1,?)""",
        (cid, bid, f"owner{tag}{i}@p{i}.example.com", utcnow(), utcnow()),
    )
    _CLEAN["biz"].add(bid)
    return bid, cid


def _enroll(conn, seq, bid, cid):
    en = new_id()
    conn.execute(
        """INSERT INTO enrollments (id, sequence_id, business_id, contact_id, status,
                                    current_step, next_send_at, created_at)
           VALUES (?,?,?,?,'active',0,?,?)""",
        (en, seq, bid, cid, utcnow(), utcnow()),
    )
    _CLEAN["en"].add(en)
    return en


def _seed_ab(conn, ws, n=20, weights=(None, None)):
    """n enrollments on a two-arm step. Returns (seq, base_id, variant_id, [en...])."""
    seq = _sequence(conn, ws)
    base = _step(conn, seq, 1, "Control copy", weight=weights[0])
    var = _step(conn, seq, 1, "Variant copy", variant_of=base, weight=weights[1])
    ens = []
    for i in range(n):
        bid, cid = _contact(conn, ws, i)
        ens.append(_enroll(conn, seq, bid, cid))
    conn.commit()
    return seq, base, var, ens


def _fake_send(monkeypatch):
    sent = []

    def fake(from_email, from_name, to_email, subject, body, **kw):
        sent.append({"to": to_email, "body": body})
        return {"provider_id": f"fake-{len(sent)}", "status": "sent", "ok": True}

    monkeypatch.setattr(routes_campaigns.mailer, "send", fake)
    return sent


def _message_variants(conn, ens):
    marks = ",".join("?" * len(ens))
    rows = conn.execute(
        f"SELECT enrollment_id, variant_step_id, body FROM messages "
        f"WHERE enrollment_id IN ({marks}) ORDER BY enrollment_id",
        tuple(ens),
    ).fetchall()
    return {r["enrollment_id"]: r["variant_step_id"] for r in rows}, {r["enrollment_id"]: r["body"] for r in rows}


def _stored_variant(conn, en, base):
    row = conn.execute(
        "SELECT variant_step_id FROM enrollment_variants WHERE enrollment_id = ? AND base_step_id = ?",
        (en, base),
    ).fetchone()
    return row["variant_step_id"] if row else None


# --------------------------------------------------------------------- tests


def test_assignment_is_stable_across_repeated_calls():
    """The same enrollment must draw the same variant every single time.

    This is the property that makes the record on the message meaningful: a
    retry or a second worker cannot move a lead from copy A to copy B.
    """
    conn = connect()
    try:
        ws = new_id()
        conn.execute(
            """INSERT INTO workspaces (id, name, slug, physical_address, created_at)
               VALUES (?,?,?,?,?)""",
            (ws, "Variant Unit Co", f"variant-unit-{ws[:8]}", "100 Main St, Lowell, OH 45744", utcnow()),
        )
        _CLEAN["ws"].add(ws)
        seq, base, var, ens = _seed_ab(conn, ws, n=12)

        first = [schedule.choose_step(conn, en, seq, 1)["id"] for en in ens]
        conn.commit()
        # A second connection models a different worker process / a restart.
        conn.close()
        conn = connect()
        again = [schedule.choose_step(conn, en, seq, 1)["id"] for en in ens]

        assert first == again
        assert all(chosen in (base, var) for chosen in first)
        # Persisted, one row per enrollment, and it agrees with the draw.
        for en, chosen in zip(ens, first):
            assert _stored_variant(conn, en, base) == chosen
        # Sanity: the hash actually splits this population rather than all-A.
        assert set(first) == {base, var}
    finally:
        conn.close()


def test_the_send_path_records_the_variant_and_never_flips(client, monkeypatch):
    """End to end through `tick`: the message carries the variant, and a re-run
    of the same step for the same lead reuses the stored draw."""
    ws = _workspace(client)
    conn = connect()
    try:
        seq, base, var, ens = _seed_ab(conn, ws, n=16)
    finally:
        conn.close()

    _fake_send(monkeypatch)
    routes_campaigns.tick(workspace_id=ws, limit=100)

    conn = connect()
    try:
        variants, bodies = _message_variants(conn, ens)
        assert len(variants) == len(ens), "tick did not send one message per enrollment"
        assert set(variants.values()) == {base, var}
        for en in ens:
            assert variants[en] == _stored_variant(conn, en, base)
            expected = "Variant copy" if variants[en] == var else "Control copy"
            assert bodies[en].startswith(expected)
    finally:
        conn.close()

    # Rewind the sequence and replay step 1 for the same leads.
    conn = connect()
    try:
        marks = ",".join("?" * len(ens))
        conn.execute(f"DELETE FROM messages WHERE enrollment_id IN ({marks})", tuple(ens))
        conn.execute(
            f"UPDATE enrollments SET current_step = 0, next_send_at = ?, status = 'active', "
            f"claimed_at = NULL, claimed_by = NULL WHERE id IN ({marks})",
            (utcnow(), *ens),
        )
        conn.commit()
    finally:
        conn.close()

    _fake_send(monkeypatch)
    routes_campaigns.tick(workspace_id=ws, limit=100)

    conn = connect()
    try:
        replay, _ = _message_variants(conn, ens)
        assert replay == variants, "a lead changed variant on a second send of the same step"
    finally:
        conn.close()


def test_configured_weights_skew_the_split():
    """Weights are relative shares: 1 vs 3 should land near 25/75, not 50/50."""
    conn = connect()
    try:
        ws = new_id()
        conn.execute(
            """INSERT INTO workspaces (id, name, slug, physical_address, created_at)
               VALUES (?,?,?,?,?)""",
            (ws, "Variant Weight Co", f"variant-weight-{ws[:8]}", "1 Main St", utcnow()),
        )
        _CLEAN["ws"].add(ws)
        seq, base, var, ens = _seed_ab(conn, ws, n=200, weights=(1, 3))
        conn.commit()

        picks = [schedule.choose_step(conn, en, seq, 1)["id"] for en in ens]
        control = sum(1 for p in picks if p == base)
        variant = len(picks) - control

        assert control + variant == len(ens)
        # Deterministic, so this is a fixed number rather than a noisy sample;
        # only the split's direction and rough size are asserted.
        assert variant > control
        assert 0.65 <= variant / len(picks) <= 0.85
    finally:
        conn.close()


def test_weighted_pick_is_deterministic():
    """Same seed, same answer — the hash must not be salted per process."""
    base, var = "step-base", "step-var"
    rows = [
        {"id": base, "variant_weight": 1},
        {"id": var, "variant_weight": 3},
    ]
    picks = [schedule.pick_variant(f"en-{i}", "step-base", rows)["id"] for i in range(50)]
    picks_again = [schedule.pick_variant(f"en-{i}", "step-base", rows)["id"] for i in range(50)]
    assert picks == picks_again
    assert set(picks) == {base, var}


def test_a_step_without_variants_behaves_exactly_as_before(client, monkeypatch):
    """No sibling variant: the control step is chosen and no A/B state is written."""
    ws = _workspace(client)
    conn = connect()
    try:
        seq = _sequence(conn, ws, name="Plain Outreach")
        base = _step(conn, seq, 1, "Only copy")
        bid, cid = _contact(conn, ws, 99)
        en = _enroll(conn, seq, bid, cid)
        conn.commit()

        chosen = schedule.choose_step(conn, en, seq, 1)
        assert chosen["id"] == base
        assert _stored_variant(conn, en, base) is None
        rows = conn.execute(
            "SELECT COUNT(*) AS n FROM enrollment_variants WHERE enrollment_id = ?", (en,)
        ).fetchone()
        assert rows["n"] == 0
    finally:
        conn.close()

    sent = _fake_send(monkeypatch)
    routes_campaigns.tick(workspace_id=ws, limit=100)

    assert sent, "tick sent nothing for a sequence without variants"
    assert sent[0]["body"].startswith("Only copy")
    conn = connect()
    try:
        row = conn.execute(
            "SELECT variant_step_id FROM messages WHERE enrollment_id = ?", (en,)
        ).fetchone()
        assert row["variant_step_id"] is None
    finally:
        conn.close()
