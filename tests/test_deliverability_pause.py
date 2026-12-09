"""LR-09: bounce and complaint rates per sending domain, and the auto-pause.

The point of these tests is not that a counter increments. It is that the *same*
provider event, delivered twice, cannot manufacture a bounce rate that pauses a
healthy domain — and that when the rate is genuinely bad, the domain leaves the
pool without a human watching a dashboard. So every case goes through the real
webhook, with a real Mailgun signature, and reads the database afterwards.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import time

import pytest
from fastapi.testclient import TestClient

from app import config, deliverability
from app.db import connect, init_db, new_id, utcnow
from app.main import app

AUTH = {"Authorization": f"Bearer {os.environ['API_TOKEN']}"}
c = TestClient(app, headers=AUTH)

DOMAIN = "mail.acme.test"
RECIPIENT = "owner@prospect.test"


def _signed(payload: dict) -> dict:
    """Forge Mailgun's signature the way Mailgun does, so the gate is real."""
    ts = str(int(time.time()))
    tok = f"test-token-{new_id()[:8]}"
    sig = hmac.new(
        os.environ["MAILGUN_SIGNING_KEY"].encode(),
        f"{ts}{tok}".encode(),
        hashlib.sha256,
    ).hexdigest()
    return {**payload, "timestamp": ts, "token": tok, "signature": sig}


def _event(kind: str, *, severity: str | None = None, recipient: str = RECIPIENT,
           ident: str | None = None, at: float | None = None) -> dict:
    """One provider event, shaped like the `event-data` Mailgun posts."""
    item: dict = {
        "event": kind,
        "recipient": recipient,
        "timestamp": at if at is not None else time.time(),
        # No message row exists for these addresses, so the envelope is what
        # identifies the domain — exactly the fallback a real orphan event takes.
        "envelope": {"sender": f"bounce@{DOMAIN}"},
        "message": {"headers": {"message-id": f"<{new_id()}@{DOMAIN}>", "from": f"Reach <hi@{DOMAIN}>"}},
    }
    if severity:
        item["severity"] = severity
    if ident:
        item["id"] = ident
    return item


def _post(item: dict) -> dict:
    r = c.post("/webhooks/mailgun/events", json=_signed(item))
    assert r.status_code == 200, r.text
    return r.json()


def _row_or_none(domain: str = DOMAIN, day: str | None = None) -> dict | None:
    day = day or utcnow()[:10]
    conn = connect()
    try:
        row = conn.execute(
            "SELECT * FROM deliverability_daily WHERE date = ? AND domain = ?", (day, domain)
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _row(domain: str = DOMAIN, day: str | None = None) -> dict:
    row = _row_or_none(domain, day)
    assert row is not None, "expected a deliverability_daily row"
    return row


def _pool_row(domain: str = DOMAIN) -> dict:
    conn = connect()
    try:
        row = conn.execute("SELECT * FROM sending_domains WHERE domain = ?", (domain,)).fetchone()
        assert row is not None, "expected a sending_domains row"
        return dict(row)
    finally:
        conn.close()


def _add_domain(domain: str = DOMAIN) -> None:
    conn = connect()
    try:
        conn.execute(
            "INSERT INTO sending_domains (id, domain, provider, status, weight, daily_cap, created_at)"
            " VALUES (?, ?, 'mailgun', 'enabled', 1, 200, ?)",
            (new_id(), domain, utcnow()),
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture(autouse=True)
def _db():
    init_db()
    # Clean only what this module creates: test.db is shared with every other
    # module, and a blanket DELETE would quietly change their fixtures.
    conn = connect()
    try:
        conn.execute("DELETE FROM deliverability_daily WHERE domain = ?", (DOMAIN,))
        conn.execute("DELETE FROM sending_domains WHERE domain = ?", (DOMAIN,))
        conn.execute("DELETE FROM events WHERE type = 'domain_disabled'")
        conn.execute("DELETE FROM events WHERE payload LIKE ?", (f"%{RECIPIENT}%",))
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def tight(monkeypatch):
    """Pause thresholds small enough to reach in a test, set through env.

    The defaults must stay conservative; the tests prove the *mechanism* by
    lowering the bar deliberately, and one test below asserts the shipped
    defaults are not hair-trigger.
    """
    monkeypatch.setenv("BOUNCE_PAUSE_RATE", "0.34")
    monkeypatch.setenv("BOUNCE_PAUSE_MIN_VOLUME", "5")
    monkeypatch.setenv("COMPLAINT_PAUSE_RATE", "0.40")
    monkeypatch.setenv("COMPLAINT_PAUSE_MIN_VOLUME", "4")
    monkeypatch.setattr(config, "_CACHED", None)
    yield
    monkeypatch.setattr(config, "_CACHED", None)


# ------------------------------------------------------------------ counting


def test_hard_bounce_increments_the_domain_rollup():
    assert _row_or_none() is None
    out = _post(_event("failed", severity="permanent"))
    assert out == {"handled": 1, "paused": []}

    row = _row()
    assert row is not None
    assert row["domain"] == DOMAIN
    assert row["bounced"] == 1
    assert row["delivered"] == 0
    assert row["complained"] == 0


def test_temporary_failure_is_not_a_hard_bounce():
    """A 4xx from the receiver is 'try again later', not a dead mailbox.

    Counting it as a bounce would pause a healthy domain because someone else's
    queue was briefly full.
    """
    _post(_event("failed", severity="temporary"))
    row = _row_or_none()
    assert row is None or row["bounced"] == 0


def test_delivered_and_complaint_events_count_their_own_columns():
    _post(_event("accepted"))
    _post(_event("delivered"))
    _post(_event("complained"))

    row = _row()
    assert row["sent"] == 1
    assert row["delivered"] == 1
    assert row["complained"] == 1
    assert row["bounced"] == 0


def test_event_is_counted_on_its_own_day_not_the_day_it_arrived():
    """A retry landing just after midnight belongs to yesterday's send.

    Driven through `record()` rather than the webhook: the signature timestamp
    and the event timestamp are the same field in this provider's payload, so a
    real request can only carry "now". The rule still has to hold for a queued
    event, and this is the seam that decides it.
    """
    day_ago = time.time() - 86400
    yesterday = time.strftime("%Y-%m-%d", time.gmtime(day_ago))
    assert yesterday != utcnow()[:10]

    conn = connect()
    try:
        deliverability.record(conn, _event("failed", severity="permanent", at=day_ago))
        conn.commit()
    finally:
        conn.close()

    old = _row_or_none(day=yesterday)
    assert old is not None and old["bounced"] == 1
    today = _row_or_none()
    assert today is None or today["bounced"] == 0


# -------------------------------------------------------------- idempotency


def test_replayed_event_does_not_double_count():
    event = _event("failed", severity="permanent", ident="mg-event-abc123")
    assert _post(event) == {"handled": 1, "paused": []}
    assert _row()["bounced"] == 1

    # Same provider event id, a new signature (Mailgun retries are new requests).
    replay = _post({**event, "id": "mg-event-abc123"})
    assert replay["handled"] == 0
    assert _row()["bounced"] == 1, "a replayed bounce must not inflate the rate"

    # And a third time, with no id at all, to prove the digest fallback holds.
    anonymous = _event("failed", severity="permanent")
    assert _post(anonymous)["handled"] == 1
    assert _post(dict(anonymous))["handled"] == 0
    assert _row()["bounced"] == 2


# ------------------------------------------------------------------- pausing


def test_threshold_breach_disables_the_domain_with_a_visible_reason(tight):
    _add_domain()
    for _ in range(5):
        _post(_event("accepted"))
    _post(_event("failed", severity="permanent"))
    assert _pool_row()["status"] == "enabled"

    # 2 hard bounces of 5 attempted = 40%, over the 34% test threshold; the
    # first bounce alone was 20% and had to leave the domain enabled.
    out = _post(_event("failed", severity="permanent"))
    assert out["paused"] == [DOMAIN]

    pool = _pool_row()
    assert pool["status"] == "disabled"
    assert "hard-bounce" in pool["disabled_reason"]
    assert "40.0%" in pool["disabled_reason"]

    # The disable is an audit event, with the numbers that caused it.
    conn = connect()
    try:
        audit = conn.execute(
            "SELECT * FROM events WHERE type = 'domain_disabled'"
        ).fetchall()
    finally:
        conn.close()
    assert len(audit) == 1
    payload = json.loads(audit[0]["payload"])
    assert payload["domain"] == DOMAIN
    assert payload["kind"] == "bounce"
    assert payload["totals"]["bounced"] == 2
    assert payload["thresholds"]["bounce_pause_rate"] == 0.34

    # An operator can see it without reading a log or the database.
    report = c.get("/api/deliverability").json()
    assert DOMAIN in report["paused"]
    entry = next(d for d in report["domains"] if d["domain"] == DOMAIN)
    assert entry["status"] == "disabled"
    assert "hard-bounce" in entry["disabled_reason"]
    assert entry["counts"]["bounced"] == 2


def test_complaint_rate_breach_also_pauses(tight):
    _add_domain()
    for _ in range(4):
        _post(_event("delivered"))
    _post(_event("complained"))  # 1 of 4 = 25%, under the 40% test threshold
    assert _pool_row()["status"] == "enabled"

    out = _post(_event("complained"))  # 2 of 4 delivered = 50% > 40%
    assert out["paused"] == [DOMAIN]
    assert "complaint" in _pool_row()["disabled_reason"]


def test_paused_domain_is_not_paused_twice(tight):
    _add_domain()
    for _ in range(5):
        _post(_event("accepted"))
    _post(_event("failed", severity="permanent"))
    _post(_event("failed", severity="permanent"))
    assert _pool_row()["status"] == "disabled"

    # Later bounces still count, but there is nothing left to pause — and no
    # second audit row claiming a fresh decision.
    out = _post(_event("failed", severity="permanent"))
    assert out["handled"] == 1
    assert out["paused"] == []
    conn = connect()
    try:
        n = conn.execute("SELECT COUNT(*) FROM events WHERE type = 'domain_disabled'").fetchone()[0]
    finally:
        conn.close()
    assert n == 1


def test_shipped_defaults_are_conservative():
    """The defaults must not pause a domain over a bad afternoon.

    Healthy senders sit under 2% hard bounce and 0.1% complaints; a guard set at
    those numbers would fire on normal traffic, so the shipped bar is looser than
    a healthy list and backed by a volume floor.
    """
    assert config.DEFAULT_BOUNCE_PAUSE_RATE <= 0.05
    assert config.DEFAULT_BOUNCE_PAUSE_MIN_VOLUME >= 20
    assert config.DEFAULT_COMPLAINT_PAUSE_RATE <= 0.005
    assert config.DEFAULT_COMPLAINT_PAUSE_MIN_VOLUME >= 50
    assert config.DEFAULT_DELIVERABILITY_WINDOW_DAYS >= 3


def test_junk_threshold_env_cannot_pause_on_the_first_bounce(monkeypatch):
    """`BOUNCE_PAUSE_RATE=0` would pause every domain on one bounce; refuse it."""
    monkeypatch.setenv("BOUNCE_PAUSE_RATE", "0")
    monkeypatch.setenv("BOUNCE_PAUSE_MIN_VOLUME", "0")
    monkeypatch.setenv("COMPLAINT_PAUSE_RATE", "nonsense")
    monkeypatch.setattr(config, "_CACHED", None)
    try:
        s = config.get_settings()
    finally:
        monkeypatch.setattr(config, "_CACHED", None)
    assert s.bounce_pause_rate == config.DEFAULT_BOUNCE_PAUSE_RATE
    assert s.bounce_pause_min_volume == 1  # floored, never zero
    assert s.complaint_pause_rate == config.DEFAULT_COMPLAINT_PAUSE_RATE


def test_a_breach_with_no_pool_row_is_reported_not_swallowed(tight):
    """A single-domain install has no pool row to disable.

    The counts and the finding must still be produced — silently counting a
    failing domain that can never be paused is exactly the blind spot this issue
    exists to close, so the breach is logged and visible through the report.
    """
    for _ in range(5):
        _post(_event("accepted"))
    _post(_event("failed", severity="permanent"))
    out = _post(_event("failed", severity="permanent"))
    assert out["handled"] == 1
    assert out["paused"] == []  # nothing in the pool to pause
    conn = connect()
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM sending_domains WHERE domain = ?", (DOMAIN,)
        ).fetchone()[0] == 0
        decision = deliverability.evaluate(conn, DOMAIN)
    finally:
        conn.close()
    assert decision is not None
    assert decision["kind"] == "bounce"
    assert "hard-bounce" in decision["reason"]

    entry = next(d for d in c.get("/api/deliverability").json()["domains"] if d["domain"] == DOMAIN)
    assert entry["status"] == "not-in-pool"
    assert entry["over_threshold"] == "bounce"
