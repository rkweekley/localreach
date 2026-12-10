"""The Monday digest has to be exact, honest about a dead week, and pure.

These tests pin three things the issue asked for:

  * every figure is the stored query's answer, asserted against a seeded
    database rather than against the renderer's own arithmetic;
  * a period with nothing in it says "no activity" instead of presenting
    zeros as a clean scorecard;
  * rendering is a pure function of one dict, so the fixture renders the same
    bytes twice and sending is a separate, DRY_RUN-respecting step.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app import digest
from app.db import connect, init_db, new_id

PERIOD_START = "2026-12-01"
PERIOD_END = "2026-12-07"

_TRACK: dict[str, set[str]] = {"ws": set(), "biz": set()}


@pytest.fixture(autouse=True)
def _schema():
    init_db()
    yield


@pytest.fixture(autouse=True)
def _cleanup():
    yield
    conn = connect()
    try:
        def purge(table, column, ids):
            ids = tuple(ids) or ("",)
            marks = ",".join("?" * len(ids))
            conn.execute(f"DELETE FROM {table} WHERE {column} IN ({marks})", ids)

        ws = _TRACK["ws"]
        biz = _TRACK["biz"]
        purge("events", "message_id", _message_provider_ids(conn, ws))
        purge("messages", "workspace_id", ws)
        purge("enrollments", "business_id", biz)
        purge("sequences", "workspace_id", ws)
        purge("campaign_prospects", "workspace_id", ws)
        purge("campaigns", "workspace_id", ws)
        purge("contacts", "business_id", biz)
        purge("businesses", "id", biz)
        purge("workspaces", "id", ws)
        conn.commit()
    finally:
        conn.close()
    for bucket in _TRACK.values():
        bucket.clear()


def _message_provider_ids(conn, workspace_ids: set[str]) -> set[str]:
    ids = tuple(workspace_ids) or ("",)
    marks = ",".join("?" * len(ids))
    got = conn.execute(
        f"SELECT provider_id FROM messages WHERE workspace_id IN ({marks})"
        " AND provider_id IS NOT NULL",
        ids,
    ).fetchall()
    return {r["provider_id"] for r in got}


def _workspace(conn, name: str, slug: str) -> str:
    ws = new_id()
    conn.execute(
        "INSERT INTO workspaces (id, name, slug, physical_address, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (ws, name, slug, "1 Main St, Lowell, OH", "2026-11-01T00:00:00+00:00"),
    )
    _TRACK["ws"].add(ws)
    return ws


def _business(conn, name: str, attempted: str | None = None) -> str:
    biz = new_id()
    conn.execute(
        "INSERT INTO businesses (id, name, source, enrich_attempted_at, created_at, updated_at)"
        " VALUES (?, ?, 'manual', ?, '2026-11-01T00:00:00+00:00', '2026-11-01T00:00:00+00:00')",
        (biz, name, attempted),
    )
    _TRACK["biz"].add(biz)
    return biz


def _contact(conn, biz: str, email: str | None = None, phone: str | None = None) -> str:
    cid = new_id()
    conn.execute(
        "INSERT INTO contacts (id, business_id, email, phone, created_at)"
        " VALUES (?, ?, ?, ?, '2026-11-01T00:00:00+00:00')",
        (cid, biz, email, phone),
    )
    return cid


def _campaign(conn, ws: str, client_biz: str) -> str:
    cid = new_id()
    conn.execute(
        "INSERT INTO campaigns (id, workspace_id, client_business_id, name, created_at, updated_at)"
        " VALUES (?, ?, ?, 'Digest campaign', '2026-11-01T00:00:00+00:00', '2026-11-01T00:00:00+00:00')",
        (cid, ws, client_biz),
    )
    return cid


def _prospect(conn, campaign: str, ws: str, biz: str, created_at: str) -> str:
    pid = new_id()
    conn.execute(
        "INSERT INTO campaign_prospects (id, campaign_id, workspace_id, business_id,"
        " source, score, classification, status, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, 'manual', 70, 'qualified', 'new', ?, ?)",
        (pid, campaign, ws, biz, created_at, created_at),
    )
    return pid


def _sequence(conn, ws: str) -> str:
    sid = new_id()
    conn.execute(
        "INSERT INTO sequences (id, workspace_id, name, status, created_at)"
        " VALUES (?, ?, 'Digest sequence', 'active', '2026-11-01T00:00:00+00:00')",
        (sid, ws),
    )
    return sid


def _enrollment(conn, seq: str, biz: str, status: str = "active") -> str:
    eid = new_id()
    conn.execute(
        "INSERT INTO enrollments (id, sequence_id, business_id, status, created_at)"
        " VALUES (?, ?, ?, ?, '2026-11-01T00:00:00+00:00')",
        (eid, seq, biz, status),
    )
    return eid


def _message(conn, ws: str, direction: str, created_at: str, provider_id: str | None = None) -> str:
    mid = new_id()
    conn.execute(
        "INSERT INTO messages (id, workspace_id, direction, provider_id, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (mid, ws, direction, provider_id, created_at),
    )
    return mid


def _event(conn, provider_id: str, kind: str, created_at: str) -> None:
    conn.execute(
        "INSERT INTO events (id, message_id, type, created_at) VALUES (?, ?, ?, ?)",
        (new_id(), provider_id, kind, created_at),
    )


def _seed_active_week(conn) -> dict[str, str]:
    """One workspace whose numbers are all known by hand.

    12 sends, 3 replies, 1 hard bounce, 4 new prospects (a fifth predates the
    period), 3 of 5 prospects contactable, 2 new prospects enrolled nowhere.
    """
    ws = _workspace(conn, "Rogers Roofing", "digest-active-" + new_id()[:8])
    campaign = _campaign(conn, ws, _business(conn, "Rogers Roofing"))

    emailed = _business(conn, "Alpha Gutters")
    _contact(conn, emailed, email="owner@alpha.example")
    phoned = _business(conn, "Bravo Siding")
    _contact(conn, phoned, phone="+17405550100")
    both = _business(conn, "Charlie Windows")
    _contact(conn, both, email="owner@charlie.example", phone="+17405550101")
    empty = _business(conn, "Delta Decks")                      # never looked at
    dried = _business(conn, "Echo Patios", "2026-11-20T00:00:00+00:00")  # looked, found nothing

    _prospect(conn, campaign, ws, emailed, "2026-12-02T09:00:00+00:00")
    _prospect(conn, campaign, ws, phoned, "2026-12-03T09:00:00+00:00")
    _prospect(conn, campaign, ws, both, "2026-12-04T09:00:00+00:00")
    _prospect(conn, campaign, ws, empty, "2026-12-05T09:00:00+00:00")
    _prospect(conn, campaign, ws, dried, "2026-11-30T09:00:00+00:00")     # outside the period

    seq = _sequence(conn, ws)
    _enrollment(conn, seq, emailed)
    _enrollment(conn, seq, both)

    for i in range(12):
        _message(
            conn,
            ws,
            "outbound",
            f"2026-12-0{2 + i % 5}T{9 + i % 8}:00:00+00:00",
            provider_id=f"mg-{ws}-{i}",
        )
    for i in range(3):
        _message(conn, ws, "inbound", f"2026-12-0{3 + i}T11:00:00+00:00")
    for i in range(5):
        _message(conn, ws, "outbound", f"2026-11-1{i}T09:00:00+00:00", provider_id=f"mg-old-{ws}-{i}")

    # The same message bounced twice (provider retry) and still counts once;
    # a bounce outside the window does not count at all.
    _event(conn, f"mg-{ws}-0", "failed", "2026-12-02T10:00:00+00:00")
    _event(conn, f"mg-{ws}-0", "failed", "2026-12-02T10:00:05+00:00")
    _event(conn, f"mg-{ws}-1", "delivered", "2026-12-02T10:01:00+00:00")
    _event(conn, f"mg-old-{ws}-0", "failed", "2026-11-15T10:00:00+00:00")
    return {"ws": ws}


def _seed_silent_workspace(conn) -> dict[str, str]:
    """Four sends, zero replies, nothing new: only one action can clear."""
    ws = _workspace(conn, "Quiet Co", "digest-quiet-" + new_id()[:8])
    campaign = _campaign(conn, ws, _business(conn, "Foxtrot Fences"))
    reachable = _business(conn, "Golf Garages")
    _contact(conn, reachable, email="owner@golf.example")
    _prospect(conn, campaign, ws, reachable, "2026-11-10T09:00:00+00:00")
    for i in range(4):
        _message(conn, ws, "outbound", f"2026-12-0{2 + i}T09:00:00+00:00", provider_id=f"mg-q-{ws}-{i}")
    return {"ws": ws}


@pytest.fixture
def active_week():
    conn = connect()
    try:
        ids = _seed_active_week(conn)
        conn.commit()
        yield ids
    finally:
        conn.close()


@pytest.fixture
def silent_week():
    conn = connect()
    try:
        ids = _seed_silent_workspace(conn)
        conn.commit()
        yield ids
    finally:
        conn.close()


def _collect(workspace_id: str, start: str = PERIOD_START, end: str = PERIOD_END) -> dict:
    conn = connect()
    try:
        return digest.collect(conn, workspace_id, start, end)
    finally:
        conn.close()


def test_collect_reports_exact_stored_figures(active_week):
    data = _collect(active_week["ws"])
    m = data["metrics"]

    assert data["has_activity"] is True
    assert data["period"] == {"start": PERIOD_START, "end": PERIOD_END}
    assert m["sends"] == 12
    assert m["replies"] == 3
    assert m["reply_rate"] == 25.0
    assert m["bounces"] == 1
    assert m["new_prospects"] == 4
    assert m["prospects"] == 5
    assert m["contactable"] == 3
    assert m["coverage_pct"] == 60.0
    assert m["uncontactable"] == 2
    assert m["uncontactable_unattempted"] == 1
    assert m["new_prospects_unenrolled"] == 2
    assert m["active_enrollments"] == 2


def test_actions_are_ranked_by_impact_and_capped_at_three(active_week):
    data = _collect(active_week["ws"])
    actions = data["actions"]

    assert [a["key"] for a in actions] == ["start_outreach", "enrich_uncontactable", "clean_bounces"]
    assert [a["impact"] for a in actions] == [2, 2, 1]
    assert actions[0]["title"] == "Enroll 2 new prospects that no sequence is touching"
    assert actions[1]["title"] == "Enrich 2 prospects with no email and no phone"
    assert actions[2]["title"] == "Suppress 1 bounced address"


def test_text_render_is_exact_and_deterministic(active_week):
    data = _collect(active_week["ws"])
    first = digest.render(data)
    second = digest.render(data)

    assert first == second
    text = first["text"]
    assert "Weekly digest - Rogers Roofing (2026-12-01 to 2026-12-07)" in text
    assert "Sends: 12" in text
    assert "Replies: 3" in text
    assert "Reply rate: 25.0%" in text
    assert "Hard bounces: 1" in text
    assert "New prospects: 4" in text
    assert "Enrichment coverage: 60.0% (3 of 5 prospects contactable)" in text
    assert "1. Enroll 2 new prospects that no sequence is touching (impact: 2)" in text
    assert "2. Enrich 2 prospects with no email and no phone (impact: 2)" in text
    assert "3. Suppress 1 bounced address (impact: 1)" in text
    assert first["subject"] == "Weekly digest: 12 sends, 3 replies (2026-12-01 to 2026-12-07, Rogers Roofing)"


def test_html_render_carries_the_same_figures(active_week):
    html = digest.render(_collect(active_week["ws"]))["html"]

    assert "<!doctype html>" in html
    assert "Rogers Roofing" in html
    assert "25.0%" in html
    assert "60.0% (3 of 5 prospects contactable)" in html
    assert "(impact: 2)" in html
    assert html.count("<li ") == 3


def test_silent_week_only_offers_the_copy_action(silent_week):
    data = _collect(silent_week["ws"])

    assert data["metrics"]["sends"] == 4
    assert data["metrics"]["replies"] == 0
    assert data["metrics"]["reply_rate"] == 0.0
    assert [a["key"] for a in data["actions"]] == ["rework_copy"]
    assert data["actions"][0]["impact"] == 4
    assert "Rewrite the sequence: 4 sends, 0 replies (impact: 4)" in digest.render_text(data)


def test_empty_period_says_no_activity(active_week):
    data = _collect(active_week["ws"], "2026-01-01", "2026-01-07")
    text = digest.render_text(data)
    html = digest.render_html(data)

    assert data["has_activity"] is False
    assert data["metrics"]["sends"] == 0
    assert data["metrics"]["reply_rate"] is None
    assert "No activity in this period: 0 sends, 0 replies, 0 new prospects, 0 hard bounces." in text
    assert "not a clean week to celebrate" in text
    # The queue is still visible even when the period is empty.
    assert "2 enrollments are active and nothing was sent" in text
    assert "Reply rate" not in text
    assert "No activity in this period." in html


def test_fully_idle_workspace_has_no_actions():
    conn = connect()
    try:
        ws = _workspace(conn, "Empty Workspace", "digest-empty-" + new_id()[:8])
        conn.commit()
        data = digest.collect(conn, ws, PERIOD_START, PERIOD_END)
    finally:
        conn.close()

    assert data["has_activity"] is False
    assert data["actions"] == []
    text = digest.render_text(data)
    assert "No activity in this period" in text
    assert "enrollments are active" not in text
    assert "subject" in digest.render(data)


def test_actions_rank_by_records_not_by_message_order():
    metrics = {
        "sends": 0,
        "replies": 0,
        "reply_rate": None,
        "bounces": 3,
        "new_prospects": 0,
        "prospects": 0,
        "contactable": 0,
        "coverage_pct": None,
        "uncontactable": 0,
        "uncontactable_unattempted": 0,
        "new_prospects_unenrolled": 0,
        "active_enrollments": 9,
    }
    actions = digest._actions(metrics)

    assert [a["key"] for a in actions] == ["stalled_sender", "clean_bounces"]
    assert actions[0]["impact"] == 9
    assert actions[0]["title"] == "Nothing was sent while 9 enrollments sit active"


def test_rendering_escapes_untrusted_names():
    data = {
        "workspace": {"id": "w", "name": "Rogers & Sons <script>x</script>", "slug": "w"},
        "period": {"start": "2026-12-01", "end": "2026-12-07"},
        "metrics": {
            "sends": 1,
            "replies": 0,
            "reply_rate": 0.0,
            "bounces": 0,
            "new_prospects": 0,
            "prospects": 0,
            "contactable": 0,
            "coverage_pct": None,
            "uncontactable": 0,
            "uncontactable_unattempted": 0,
            "new_prospects_unenrolled": 0,
            "active_enrollments": 0,
        },
        "has_activity": True,
        "actions": [
            {"key": "rework_copy", "title": "Rewrite <b>now</b>", "detail": "a & b", "impact": 1}
        ],
    }
    html = digest.render_html(data)

    assert "<script>" not in html
    assert "Rogers &amp; Sons &lt;script&gt;" in html
    assert "Rewrite &lt;b&gt;now&lt;/b&gt;" in html
    assert "a &amp; b" in html


def test_send_respects_dry_run(monkeypatch, active_week):
    def _boom(*args, **kwargs):  # pragma: no cover - must never run
        raise AssertionError("mailer.send called while DRY_RUN is on")

    monkeypatch.setattr(digest.mailer, "send", _boom)
    result = digest.send_digest(
        SimpleNamespace(dry_run=True, mailgun_sender="digest@example.com", mailgun_sender_name="LocalReach"),
        "owner@example.com",
        "Weekly digest",
        "body",
    )

    assert result == {
        "sent": False,
        "dry_run": True,
        "status": "dry_run",
        "detail": "DRY_RUN=1: digest rendered but not sent",
    }


def test_send_without_sender_is_unconfigured(monkeypatch):
    monkeypatch.setattr(digest.mailer, "send", lambda *a, **k: pytest.fail("no transport without a sender"))
    result = digest.send_digest(
        SimpleNamespace(dry_run=False, mailgun_sender="", mailgun_sender_name=""),
        "owner@example.com",
        "Weekly digest",
        "body",
    )

    assert result["sent"] is False
    assert result["status"] == "unconfigured"


def test_send_uses_mailer_when_configured(monkeypatch):
    captured: dict[str, tuple] = {}

    def _fake_send(*args):
        captured["args"] = args
        return {"ok": True, "provider_id": "mg-1", "status": "accepted", "detail": ""}

    monkeypatch.setattr(digest.mailer, "send", _fake_send)
    result = digest.send_digest(
        SimpleNamespace(dry_run=False, mailgun_sender="digest@example.com", mailgun_sender_name="LocalReach"),
        "owner@example.com",
        "Weekly digest",
        "body text",
    )

    assert result["sent"] is True
    assert result["provider_id"] == "mg-1"
    assert captured["args"] == ("digest@example.com", "LocalReach", "owner@example.com", "Weekly digest", "body text")
