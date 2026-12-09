"""Per-sending-domain daily caps and the warm-up (ramp) curve — LR-08.

The rule under test: a domain's ceiling for today is
`min(configured daily_cap, ramp allowance for its age)`, and usage is counted
from actual outbound messages, never from enrollments.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

import pytest

from app import compliance, config, sending
from app.db import connect, init_db, new_id, utcnow

CREATED: dict[str, list[str]] = {"workspaces": [], "domains": [], "businesses": []}


def _iso(days_ago: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).replace(
        microsecond=0
    ).isoformat()


def _workspace() -> str:
    ws_id = new_id()
    conn = connect()
    conn.execute(
        "INSERT INTO workspaces (id,name,slug,physical_address,daily_send_cap,created_at)"
        " VALUES (?,?,?,?,?,?)",
        (ws_id, "Ramp Co", f"ramp-{ws_id[:12]}", "1 Main St, Lisbon OH", 1000, utcnow()),
    )
    conn.commit()
    conn.close()
    CREATED["workspaces"].append(ws_id)
    return ws_id


def _domain(age_days: int = 0, cap: int | None = None) -> str:
    domain = f"d{new_id()[:10]}.ramp.test"
    conn = connect()
    conn.execute(
        "INSERT INTO sending_domains (id,domain,provider,status,weight,daily_cap,created_at)"
        " VALUES (?,?,?,?,?,?,?)",
        (new_id(), domain, "mailgun", "enabled", 1, cap, _iso(age_days)),
    )
    conn.commit()
    conn.close()
    CREATED["domains"].append(domain)
    return domain


def _send(workspace_id: str, domain: str, count: int = 1, days_ago: int = 0,
          direction: str = "outbound", send_domain: bool = True) -> None:
    """Record `count` messages that look like they went out from `domain`."""
    stamp = _iso(days_ago)
    conn = connect()
    conn.executemany(
        "INSERT INTO messages (id,workspace_id,direction,from_email,to_email,"
        "sending_domain,sent_at,created_at) VALUES (?,?,?,?,?,?,?,?)",
        [
            (new_id(), workspace_id, direction, f"outreach@{domain}",
             f"owner{i}@target.test", domain if send_domain else None, stamp, stamp)
            for i in range(count)
        ],
    )
    conn.commit()
    conn.close()


def _check(workspace_id: str, domain: str, cap: int = 10**6) -> compliance.Verdict:
    return compliance.check_send(
        workspace_id, "owner@target.test", "verified", f"outreach@{domain}", cap
    )


@pytest.fixture(scope="module", autouse=True)
def _db():
    init_db()
    yield
    conn = connect()
    for ws_id in CREATED["workspaces"]:
        conn.execute("DELETE FROM messages WHERE workspace_id = ?", (ws_id,))
        conn.execute(
            "DELETE FROM enrollments WHERE sequence_id IN"
            " (SELECT id FROM sequences WHERE workspace_id = ?)", (ws_id,)
        )
        conn.execute("DELETE FROM sequences WHERE workspace_id = ?", (ws_id,))
    for domain in CREATED["domains"]:
        conn.execute("DELETE FROM sending_domains WHERE domain = ?", (domain,))
    for biz in CREATED["businesses"]:
        conn.execute("DELETE FROM businesses WHERE id = ?", (biz,))
    for ws_id in CREATED["workspaces"]:
        conn.execute("DELETE FROM workspaces WHERE id = ?", (ws_id,))
    conn.commit()
    conn.close()


@pytest.fixture(autouse=True)
def _reset_settings():
    """Every test starts and ends on the shipped default ramp curve."""
    config.reset_settings_cache()
    yield
    os.environ.pop("SEND_RAMP", None)
    config.reset_settings_cache()


def test_default_ramp_is_a_documented_conservative_curve():
    ramp = config.DEFAULT_SEND_RAMP
    assert len(ramp) == 30, "the table must document day 1..30"
    assert ramp[0] <= 10, "day one must be conservative"
    assert all(b > a for a, b in zip(ramp, ramp[1:])), "the curve must only grow"
    assert config.get_settings().send_ramp == ramp


def test_day_one_domain_is_capped_by_the_ramp_not_the_configured_cap():
    ws_id = _workspace()
    domain = _domain(age_days=0, cap=500)

    rule = sending.limit_for(domain)
    assert rule is not None
    assert (rule["age_days"], rule["ramp_allowance"]) == (1, config.DEFAULT_SEND_RAMP[0])
    assert rule["effective"] == config.DEFAULT_SEND_RAMP[0], "day 1 must win over a 500/day cap"

    _send(ws_id, domain, config.DEFAULT_SEND_RAMP[0] - 1)
    assert _check(ws_id, domain), "still under the day-1 allowance"

    _send(ws_id, domain)
    verdict = _check(ws_id, domain)
    assert not verdict, "the day-1 allowance must refuse the next message"
    assert verdict.reason == "domain_daily_cap"


def test_matured_domain_ignores_the_ramp():
    ws_id = _workspace()
    # Age 95 is past the table; the ramp must stop constraining the domain.
    domain = _domain(age_days=95, cap=4)

    rule = sending.limit_for(domain)
    assert rule is not None
    assert rule["ramp_allowance"] is None, "a matured domain has no ramp ceiling"
    assert rule["effective"] == 4, "only the configured cap applies once matured"

    _send(ws_id, domain, 3)
    assert _check(ws_id, domain)
    _send(ws_id, domain)
    verdict = _check(ws_id, domain)
    assert not verdict and verdict.reason == "domain_daily_cap"


def test_configured_cap_below_the_ramp_still_wins():
    ws_id = _workspace()
    domain = _domain(age_days=20, cap=2)  # day 20 allows 150; the cap says 2

    rule = sending.limit_for(domain)
    assert rule is not None
    assert rule["effective"] == 2

    _send(ws_id, domain, 2)
    assert not _check(ws_id, domain)


def test_unregistered_domain_keeps_the_workspace_cap_only():
    ws_id = _workspace()
    domain = "nobody-registered-this.ramp.test"

    assert sending.limit_for(domain) is None, "no row means no per-domain ceiling"
    _send(ws_id, domain, 500)
    assert _check(ws_id, domain), "the workspace cap is the only ceiling here"
    assert not _check(ws_id, domain, cap=500), "the workspace cap still applies"


def test_refusal_names_the_domain_and_the_ramp_day():
    ws_id = _workspace()
    domain = _domain(age_days=0, cap=500)
    _send(ws_id, domain, config.DEFAULT_SEND_RAMP[0])

    verdict = _check(ws_id, domain)
    assert verdict.reason == "domain_daily_cap"
    assert domain in verdict.detail, "the refusal must name the domain"

    # The workspace cap keeps its own reason: the two refusals are distinct.
    other_ws = _workspace()
    _send(other_ws, domain)
    workspace_cap = _check(other_ws, domain, cap=1)
    assert workspace_cap.reason == "daily_cap"
    assert "domain_daily_cap" not in workspace_cap.detail


def test_usage_counts_outbound_today_only():
    ws_id = _workspace()
    domain = _domain(age_days=0, cap=500)
    allowance = config.DEFAULT_SEND_RAMP[0]

    _send(ws_id, domain, allowance - 1, days_ago=1)      # yesterday
    _send(ws_id, domain, allowance, direction="inbound")  # replies we received
    assert sending.sent_today(ws_id, domain) == 0, "only today's outbound rows count"
    assert _check(ws_id, domain)

    _send(ws_id, domain, allowance)
    assert sending.sent_today(ws_id, domain) == allowance
    assert not _check(ws_id, domain)


def test_usage_counts_sends_not_enrollments():
    ws_id = _workspace()
    domain = _domain(age_days=0, cap=500)
    biz_id = new_id()

    conn = connect()
    conn.execute(
        "INSERT INTO businesses (id,name,source,created_at,updated_at) VALUES (?,?,?,?,?)",
        (biz_id, "Ramp Target", "manual", utcnow(), utcnow()),
    )
    seq_id = new_id()
    conn.execute(
        "INSERT INTO sequences (id,workspace_id,name,status,created_at)"
        " VALUES (?,?,?,?,?)",
        (seq_id, ws_id, "Ramp seq", "active", utcnow()),
    )
    conn.execute(
        "INSERT INTO enrollments (id,sequence_id,business_id,status,next_send_at,created_at)"
        " VALUES (?,?,?,?,?,?)",
        (new_id(), seq_id, biz_id, "active", utcnow(), utcnow()),
    )
    conn.commit()
    conn.close()
    CREATED["businesses"].append(biz_id)

    # Enrolling is not sending: nothing has left the domain, so nothing is used.
    assert sending.sent_today(ws_id, domain) == 0
    verdict = compliance.check_send(
        ws_id, "owner@target.test", "verified", f"outreach@{domain}", 10**6
    )
    assert verdict, "an enrollment check must not consume the domain's allowance"

    _send(ws_id, domain, config.DEFAULT_SEND_RAMP[0])
    assert sending.sent_today(ws_id, domain) == config.DEFAULT_SEND_RAMP[0]
    assert not _check(ws_id, domain), "real sends are what fill the cap"


def test_ramp_table_is_config_driven_and_rejects_junk():
    ws_id = _workspace()
    os.environ["SEND_RAMP"] = "2,4,6"
    config.reset_settings_cache()
    domain = _domain(age_days=1, cap=500)

    assert config.get_settings().send_ramp == (2, 4, 6)
    rule = sending.limit_for(domain)
    assert rule is not None and (rule["age_days"], rule["effective"]) == (2, 4)
    _send(ws_id, domain, 4)
    assert not _check(ws_id, domain), "the tuned table is what the gate enforces"

    for junk in ("", "5,x,9", "0,5", "-3"):
        os.environ["SEND_RAMP"] = junk
        config.reset_settings_cache()
        assert config.get_settings().send_ramp == config.DEFAULT_SEND_RAMP, junk


def test_age_days_is_day_one_on_creation_and_none_when_unreadable():
    assert sending.age_days(_iso(0)) == 1
    assert sending.age_days(_iso(29)) == 30
    assert sending.age_days("not-a-date") is None
    assert sending.ramp_allowance(None) is None, "an unknown age must not look warmed up"
