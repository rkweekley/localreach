"""LR-10: a sending domain cannot be enabled while its DNS is broken.

The failure these tests defend against is silent: a domain that was verified in
Mailgun months ago, whose SPF record was later cleaned up by whoever manages the
zone, and which then spends a month sending mail that receivers quietly mark as
unauthenticated. Nothing in the pool notices - `status` is just a string. So the
preflight is exercised through the real HTTP surface with a fake resolver, and
the assertions are about what an operator can act on: which record is missing,
what to publish, and who overrode the refusal.

No network: every lookup goes through an injected `resolver(name, rtype)` that
mirrors `verify._doh`'s return shape.
"""
from __future__ import annotations

import json
import os

import pytest
from fastapi.testclient import TestClient

from app import deliverability
from app.db import connect, init_db, utcnow
from app.main import app

AUTH = {"Authorization": f"Bearer {os.environ['API_TOKEN']}"}
c = TestClient(app, headers=AUTH)

SUFFIX = "preflight.test"
SPF_RECORD = "v=spf1 include:mailgun.org ~all"
DKIM_RECORD = "v=DKIM1; k=rsa; p=MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQC7example"
DMARC_RECORD = "v=DMARC1; p=none; rua=mailto:dmarc@example.test"


def _domain(label: str) -> str:
    return f"{label}.{SUFFIX}"


def _zone(domain: str, *, spf: str | None = SPF_RECORD,
          dkim: str | None = DKIM_RECORD, dmarc: str | None = DMARC_RECORD) -> dict:
    """The three records a healthy sending domain publishes.

    `None` omits the record entirely, which is how a zone looks after someone
    deletes a TXT row - the case this whole issue exists for.
    """
    zone = {}
    if spf is not None:
        zone[(domain, "TXT")] = (0, [f'"{spf}"'])
    if dkim is not None:
        zone[(f"{deliverability.DKIM_SELECTOR}._domainkey.{domain}", "TXT")] = (0, [f'"{dkim}"'])
    if dmarc is not None:
        zone[(f"_dmarc.{domain}", "TXT")] = (0, [f'"{dmarc}"'])
    return zone


def _resolver(zone: dict, broken: set[str] | None = None):
    """Fake DoH: `(NOERROR, answers)` when the name exists, `(NXDOMAIN, [])` when
    it does not, `(SERVFAIL, [])` for names the test says are unresolvable.
    """
    broken = broken or set()

    def resolve(name: str, rtype: str):
        key = (name.lower().rstrip("."), rtype)
        if key[0] in broken:
            return 2, []
        return zone.get(key, (3, []))

    return resolve


def _by_record(report: dict) -> dict:
    return {check["record"]: check for check in report["checks"]}


def _row(domain: str):
    conn = connect()
    try:
        return conn.execute(
            "SELECT * FROM sending_domains WHERE domain = ?", (domain,)
        ).fetchone()
    finally:
        conn.close()


def _activated_events(domain: str) -> list[dict]:
    conn = connect()
    try:
        found = conn.execute(
            "SELECT * FROM events WHERE type = 'domain_activated' AND payload LIKE ?"
            " ORDER BY created_at DESC",
            (f"%{domain}%",),
        ).fetchall()
    finally:
        conn.close()
    return [{**dict(row), "payload": json.loads(row["payload"])} for row in found]


@pytest.fixture(autouse=True)
def _clean():
    """Leave only this module's own rows behind, in the shared test database."""
    init_db()

    def wipe():
        conn = connect()
        try:
            conn.execute("DELETE FROM sending_domains WHERE domain LIKE ?", (f"%.{SUFFIX}",))
            conn.execute("DELETE FROM events WHERE payload LIKE ?", (f"%.{SUFFIX}%",))
            conn.commit()
        finally:
            conn.close()

    wipe()
    yield
    wipe()


# ------------------------------------------------------------------ preflight


def test_all_three_records_pass_with_their_raw_text():
    domain = _domain("healthy")
    report = deliverability.preflight(domain, resolver=_resolver(_zone(domain)))

    assert report["ok"] is True
    assert report["failures"] == []

    checks = _by_record(report)
    assert set(checks) == {"spf", "dkim", "dmarc"}
    assert checks["spf"]["status"] == "pass"
    assert checks["spf"]["raw"] == SPF_RECORD
    assert checks["dkim"]["status"] == "pass"
    assert checks["dkim"]["raw"] == DKIM_RECORD
    assert checks["dmarc"]["status"] == "pass"
    assert checks["dmarc"]["raw"] == DMARC_RECORD
    assert checks["dmarc"]["policy"] == "none"


def test_missing_spf_names_the_record_and_the_text_to_publish():
    domain = _domain("nospf")
    report = deliverability.preflight(domain, resolver=_resolver(_zone(domain, spf=None)))

    assert report["ok"] is False
    check = _by_record(report)["spf"]
    assert check["status"] == "fail"
    assert check["found"] is False
    assert "missing SPF TXT record" in check["detail"]
    assert domain in check["detail"]
    # Actionable, not "failed": the operator gets the zone entry to create.
    assert check["publish"] == f'TXT {domain} = "{SPF_RECORD}"'


def test_spf_that_does_not_authorize_the_provider_is_a_failure():
    """A record that exists but omits Mailgun is a record that fails our mail."""
    domain = _domain("wrongspf")
    zone = _zone(domain, spf="v=spf1 include:_spf.google.com ~all")
    check = _by_record(deliverability.preflight(domain, resolver=_resolver(zone)))["spf"]

    assert check["status"] == "fail"
    assert "include:mailgun.org" in check["detail"]
    assert "include:mailgun.org" in check["publish"]
    assert check["publish"].startswith(f'TXT {domain} = "v=spf1')


def test_missing_dkim_names_the_selector_and_the_name_to_publish():
    domain = _domain("nodkim")
    report = deliverability.preflight(domain, resolver=_resolver(_zone(domain, dkim=None)))

    check = _by_record(report)["dkim"]
    assert check["status"] == "fail"
    assert check["name"] == f"mailgun._domainkey.{domain}"
    assert "missing DKIM TXT record" in check["detail"]
    assert "'mailgun'" in check["detail"]
    assert check["name"] in check["publish"]
    assert "v=DKIM1" in check["publish"]


def test_missing_dmarc_names_the_record_and_a_policy_to_publish():
    domain = _domain("nodmarc")
    report = deliverability.preflight(domain, resolver=_resolver(_zone(domain, dmarc=None)))

    check = _by_record(report)["dmarc"]
    assert check["status"] == "fail"
    assert "missing DMARC TXT record" in check["detail"]
    assert check["name"] == f"_dmarc.{domain}"
    assert check["publish"] == f'TXT _dmarc.{domain} = "v=DMARC1; p=none; rua=mailto:dmarc@{domain}"'


def test_dmarc_record_without_a_policy_tag_is_a_failure():
    domain = _domain("loosedmarc")
    zone = _zone(domain, dmarc="v=DMARC1; rua=mailto:dmarc@example.test")
    check = _by_record(deliverability.preflight(domain, resolver=_resolver(zone)))["dmarc"]

    assert check["status"] == "fail"
    assert "p=" in check["detail"]
    assert check["found"] is True
    assert check["raw"] == "v=DMARC1; rua=mailto:dmarc@example.test"


def test_an_unanswered_lookup_is_never_a_pass():
    """SERVFAIL is not evidence the record exists.

    If a DNS outage counted as "fine", the preflight would fail open exactly
    when the install is least able to notice.
    """
    domain = _domain("dnsdown")
    resolver = _resolver(_zone(domain), broken={domain})
    report = deliverability.preflight(domain, resolver=resolver)

    check = _by_record(report)["spf"]
    assert report["ok"] is False
    assert check["status"] == "unknown"
    assert "lookup itself failed" in check["detail"]
    assert report["failures"] == ["spf"]


def test_preflight_rejects_a_string_that_is_not_a_domain():
    with pytest.raises(ValueError):
        deliverability.preflight("not a domain", resolver=_resolver({}))


# ----------------------------------------------------------------- activation


def test_activation_refuses_a_failing_preflight_and_writes_nothing():
    domain = _domain("refused")
    conn = connect()
    try:
        out = deliverability.activate(
            conn, domain, actor="ops", resolver=_resolver(_zone(domain, dmarc=None))
        )
        conn.commit()
    finally:
        conn.close()

    assert out["activated"] is False
    assert out["reason"] == "preflight_failed"
    assert out["preflight"]["ok"] is False
    assert _row(domain) is None
    assert _activated_events(domain) == []


def test_activation_enables_a_domain_whose_three_records_pass():
    domain = _domain("approved")
    conn = connect()
    try:
        out = deliverability.activate(
            conn, domain, actor="ryan", resolver=_resolver(_zone(domain))
        )
        conn.commit()
    finally:
        conn.close()

    assert out["activated"] is True
    assert out["created"] is True
    assert out["forced"] is False

    row = _row(domain)
    assert row["status"] == "enabled"
    assert row["activated_at"] == out["activated_at"]
    assert row["activated_by"] == "ryan"

    event = _activated_events(domain)[0]
    assert event["payload"]["forced"] is False
    assert event["payload"]["actor"] == "ryan"
    assert [check["status"] for check in event["payload"]["checks"]] == ["pass"] * 3


def test_force_without_an_actor_is_refused():
    """An override nobody signed is indistinguishable from a mistake."""
    domain = _domain("anonforce")
    conn = connect()
    try:
        with pytest.raises(ValueError):
            deliverability.activate(
                conn, domain, force=True, resolver=_resolver(_zone(domain, spf=None))
            )
        conn.commit()
    finally:
        conn.close()

    assert _row(domain) is None


def test_force_records_who_forced_it_and_what_was_broken():
    domain = _domain("forced")
    conn = connect()
    try:
        out = deliverability.activate(
            conn,
            domain,
            actor="ryan@cyberalsolutions.com",
            force=True,
            resolver=_resolver(_zone(domain, spf=None)),
        )
        conn.commit()
    finally:
        conn.close()

    assert out["activated"] is True
    assert out["forced"] is True

    row = _row(domain)
    assert row["status"] == "enabled"
    assert row["activated_by"] == "ryan@cyberalsolutions.com"

    event = _activated_events(domain)[0]
    assert event["payload"]["forced"] is True
    assert event["payload"]["actor"] == "ryan@cyberalsolutions.com"
    spf = next(c for c in event["payload"]["checks"] if c["record"] == "spf")
    assert spf["status"] == "fail"
    assert "missing SPF TXT record" in spf["detail"]


# ---------------------------------------------------------------------- route


def test_route_refuses_activation_with_the_report_in_the_body(monkeypatch):
    domain = _domain("routrefuse")
    monkeypatch.setattr(deliverability, "_default_resolver", _resolver(_zone(domain, dkim=None)))

    resp = c.post("/api/sending-domains", json={"domain": domain, "actor": "ops"})

    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["activated"] is False
    assert detail["preflight"]["ok"] is False
    dkim = next(c for c in detail["preflight"]["checks"] if c["record"] == "dkim")
    assert dkim["status"] == "fail"
    assert "missing DKIM TXT record" in dkim["detail"]
    assert _row(domain) is None


def test_route_activates_a_domain_with_passing_dns(monkeypatch):
    domain = _domain("routeok")
    monkeypatch.setattr(deliverability, "_default_resolver", _resolver(_zone(domain)))

    resp = c.post("/api/sending-domains", json={"domain": domain, "actor": "ops"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["activated"] is True
    assert body["preflight"]["ok"] is True
    assert _row(domain)["status"] == "enabled"


def test_route_rejects_forcing_without_an_actor(monkeypatch):
    domain = _domain("routeanon")
    monkeypatch.setattr(deliverability, "_default_resolver", _resolver(_zone(domain, spf=None)))

    resp = c.post("/api/sending-domains", json={"domain": domain, "force": True})

    assert resp.status_code == 422
    assert "actor" in resp.json()["detail"]
    assert _row(domain) is None


def test_route_preflight_is_read_only_and_rejects_a_non_domain(monkeypatch):
    domain = _domain("routecheck")
    monkeypatch.setattr(deliverability, "_default_resolver", _resolver(_zone(domain, dmarc=None)))

    ok = c.post("/api/sending-domains/preflight", json={"domain": domain})
    assert ok.status_code == 200
    assert ok.json()["checks"][2]["record"] == "dmarc"
    assert ok.json()["ok"] is False
    assert _row(domain) is None

    bad = c.post("/api/sending-domains/preflight", json={"domain": "not a domain"})
    assert bad.status_code == 422
