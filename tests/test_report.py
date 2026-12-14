"""LR-25: the white-label client report.

The report reuses the digest's stored queries, adds only the named reads for
campaign runs, delivered leads and signals, and never invents a benchmark. These
tests pin exact figures on a hand-built fixture, the plain no-activity message,
and the API's 400/404 behaviour.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import report
from app.db import connect, init_db, new_id
from app.main import app

INDEX = Path(__file__).resolve().parents[1] / "app" / "static" / "index.html"
START = "2026-12-01"
END = "2026-12-07"


@pytest.fixture(scope="module", autouse=True)
def _db():
    init_db()


@pytest.fixture()
def client():
    return TestClient(app, headers={"Authorization": f"Bearer {os.environ['API_TOKEN']}"})


def _workspace(conn, name: str) -> str:
    ws = new_id()
    conn.execute(
        "INSERT INTO workspaces (id, name, slug, physical_address, daily_send_cap, created_at)"
        " VALUES (?, ?, ?, '1 Main St, Lowell, OH', 40, '2026-11-01T00:00:00+00:00')",
        (ws, name, "lr25-" + ws[:10]),
    )
    return ws


def _business(conn, name: str) -> str:
    biz = new_id()
    conn.execute(
        "INSERT INTO businesses (id, name, category, city, state, source, created_at, updated_at)"
        " VALUES (?, ?, 'roofing', 'Lowell', 'OH', 'manual',"
        " '2026-11-01T00:00:00+00:00', '2026-11-01T00:00:00+00:00')",
        (biz, name),
    )
    return biz


def _campaign(conn, ws: str, client_biz: str, name: str) -> str:
    cid = new_id()
    conn.execute(
        "INSERT INTO campaigns (id, workspace_id, client_business_id, name, status,"
        " created_at, updated_at)"
        " VALUES (?, ?, ?, ?, 'active', '2026-11-01T00:00:00+00:00',"
        " '2026-11-01T00:00:00+00:00')",
        (cid, ws, client_biz, name),
    )
    return cid


def _seed_report_fixture(conn) -> dict[str, str]:
    """A workspace whose report figures are known by hand.

    2 campaign runs over 2 campaigns, 6 prospects discovered in the period (one
    more predates it), 2 leads delivered, 15 sends, 3 replies (20.0%), one hard
    bounce, and 3 signals where the newest highest-weight one must sort first.
    """
    ws = _workspace(conn, "Rogers Roofing")
    client_biz = _business(conn, "Rogers Roofing")
    fall = _campaign(conn, ws, client_biz, "Fall Gutters")
    spring = _campaign(conn, ws, client_biz, "Spring Roofs")

    for cid, started, status in (
        (fall, "2026-12-02T09:00:00+00:00", "done"),
        (spring, "2026-12-05T09:00:00+00:00", "partial"),
    ):
        conn.execute(
            "INSERT INTO campaign_runs (id, campaign_id, workspace_id, status,"
            " started_at, finished_at, stats, limitations)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                new_id(), cid, ws, status, started,
                "2026-12-05T10:00:00+00:00",
                '{"raw": 40, "kept": 6}',
                '["limited to three counties"]',
            ),
        )
    # A run outside the period must not be counted.
    conn.execute(
        "INSERT INTO campaign_runs (id, campaign_id, workspace_id, status, started_at)"
        " VALUES (?, ?, ?, 'done', '2026-11-20T09:00:00+00:00')",
        (new_id(), fall, ws),
    )

    for i in range(6):
        biz = _business(conn, f"Prospect {i}")
        conn.execute(
            "INSERT INTO campaign_prospects (id, campaign_id, workspace_id, business_id,"
            " created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                new_id(), fall, ws, biz,
                f"2026-12-0{2 + i % 5}T09:00:00+00:00",
                f"2026-12-0{2 + i % 5}T09:00:00+00:00",
            ),
        )
    old_biz = _business(conn, "Old Prospect")
    conn.execute(
        "INSERT INTO campaign_prospects (id, campaign_id, workspace_id, business_id,"
        " created_at, updated_at)"
        " VALUES (?, ?, ?, ?, '2026-11-28T09:00:00+00:00', '2026-11-28T09:00:00+00:00')",
        (new_id(), fall, ws, old_biz),
    )

    lead_a = _business(conn, "Alpha Gutters")
    lead_b = _business(conn, "Bravo Siding")
    for biz, fit, made in (
        (lead_a, 88, "2026-12-03T10:00:00+00:00"),
        (lead_b, 74, "2026-12-06T10:00:00+00:00"),
    ):
        conn.execute(
            "INSERT INTO client_leads (id, workspace_id, client_business_id, business_id,"
            " fit, status, origin, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, 'new', 'research', ?, ?)",
            (new_id(), ws, client_biz, biz, fit, made, made),
        )
    old_lead = _business(conn, "Outside Lead")
    conn.execute(
        "INSERT INTO client_leads (id, workspace_id, client_business_id, business_id,"
        " fit, status, origin, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, 60, 'new', 'manual', '2026-11-25T10:00:00+00:00',"
        " '2026-11-25T10:00:00+00:00')",
        (new_id(), ws, client_biz, old_lead),
    )

    for kind, title, weight, observed in (
        ("site_gap", "No mobile booking form", 1.2, "2026-12-04T10:00:00+00:00"),
        ("hiring", "Hiring two crews", 2.5, "2026-12-05T10:00:00+00:00"),
        ("review_volume", "Only 7 reviews", 0.8, "2026-12-03T10:00:00+00:00"),
        ("hiring", "Old signal", 9.0, "2026-11-15T10:00:00+00:00"),
    ):
        conn.execute(
            "INSERT INTO lead_signals (id, workspace_id, client_business_id, business_id,"
            " campaign_id, kind, title, detail, evidence, source_url, origin,"
            " confidence, weight, observed_at, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, 'detail text', 'seen on site',"
            " 'https://example.test/source', 'fact', 'medium', ?, ?, ?)",
            (
                new_id(), ws, client_biz, lead_a, fall, kind, title, weight,
                observed, observed,
            ),
        )

    for i in range(15):
        provider_id = f"mg-lr25-{ws}-{i}"
        conn.execute(
            "INSERT INTO messages (id, workspace_id, direction, provider_id, created_at)"
            " VALUES (?, ?, 'outbound', ?, ?)",
            (
                new_id(), ws, provider_id,
                f"2026-12-0{2 + i % 5}T{9 + i % 8}:00:00+00:00",
            ),
        )
        if i == 0:
            conn.execute(
                "INSERT INTO events (id, message_id, type, created_at)"
                " VALUES (?, ?, 'failed', '2026-12-02T10:00:00+00:00')",
                (new_id(), provider_id),
            )
    for i in range(3):
        conn.execute(
            "INSERT INTO messages (id, workspace_id, direction, created_at)"
            " VALUES (?, ?, 'inbound', ?)",
            (new_id(), ws, f"2026-12-0{3 + i}T11:00:00+00:00"),
        )
    return {"ws": ws}


@pytest.fixture()
def fixture_ws():
    conn = connect()
    try:
        ids = _seed_report_fixture(conn)
        conn.commit()
        yield ids
    finally:
        conn.close()


def test_build_reports_exact_stored_figures(fixture_ws):
    conn = connect()
    try:
        data = report.build(conn, fixture_ws["ws"], START, END)
    finally:
        conn.close()

    assert data["brand"]["provider"] == "Cyberal Solutions"
    assert data["workspace"]["name"] == "Rogers Roofing"
    assert data["period"] == {"start": START, "end": END}
    assert data["has_data"] is True
    assert data["message"] is None
    assert data["campaigns_run"]["count"] == 2
    assert data["campaigns_run"]["distinct_campaigns"] == 2
    assert data["campaigns_run"]["runs"][0]["campaign_name"] == "Spring Roofs"
    assert data["prospects_discovered"] == 6
    assert data["leads_delivered"]["count"] == 2
    assert data["emails_sent"] == 15
    assert data["emails_replied"] == 3
    assert data["reply_rate"] == 20.0
    assert data["bounces"] == 1
    # Highest weight in the period wins; the out-of-period 9.0 signal is absent.
    assert [s["title"] for s in data["top_signals"]][0] == "Hiring two crews"
    assert all(s["title"] != "Old signal" for s in data["top_signals"])
    assert data["next_actions"]


def test_empty_period_says_so_plainly(fixture_ws):
    conn = connect()
    try:
        data = report.build(conn, fixture_ws["ws"], "2030-01-01", "2030-01-31")
    finally:
        conn.close()

    assert data["has_data"] is False
    assert data["message"] == report.NO_ACTIVITY
    assert data["campaigns_run"]["count"] == 0
    assert data["emails_sent"] == 0


def test_endpoint_serves_report_and_validates_input(client, fixture_ws):
    r = client.get(
        f"/api/report/{fixture_ws['ws']}?start={START}&end={END}"
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["emails_sent"] == 15
    assert body["reply_rate"] == 20.0
    assert body["campaigns_run"]["count"] == 2

    empty = client.get(
        f"/api/report/{fixture_ws['ws']}?start=2030-01-01&end=2030-01-31"
    ).json()
    assert empty["message"] == report.NO_ACTIVITY
    assert empty["has_data"] is False

    assert client.get("/api/report/does-not-exist").status_code == 404
    assert client.get(
        f"/api/report/{fixture_ws['ws']}?start=not-a-date&end={END}"
    ).status_code == 400
    assert client.get(
        f"/api/report/{fixture_ws['ws']}?start={END}&end={START}"
    ).status_code == 400


def test_report_endpoint_requires_auth(fixture_ws):
    r = TestClient(app).get(f"/api/report/{fixture_ws['ws']}")
    assert r.status_code == 401


def test_spa_has_printable_report_view():
    html = INDEX.read_text()
    assert 'data-view="report"' in html
    assert "viewReport" in html
    assert "/api/report/" in html
    assert "@media print" in html
