"""Coverage must be counted, not implied.

`contact_completeness` answered "how many prospects have a phone number" and
reported it as a single percentage, so an operator could not tell a database
that is thin from an email finder that is switched off. The coverage endpoint
reports the whole partition - email only, phone only, both, neither - plus each
provider's status, and it must stay internally consistent: the buckets have to
add up to the total, the percentages to 100, and a provider that never ran must
never be presented as a provider that ran and found nothing.

The fixture below is deliberately small enough to check by hand: five
prospects split 1/1/1/2 across two campaigns, of which three are contactable.
"""

import os

import pytest
from fastapi.testclient import TestClient

from app import config, db
from app.db import new_id, utcnow
from app.main import app
from app.sources import enrich_registry
from app.sources.base import EnrichContext, EnrichProvider, EnrichResult

AUTH = {"Authorization": f"Bearer {os.environ['API_TOKEN']}"}
c = TestClient(app, headers=AUTH)


@pytest.fixture(autouse=True)
def _schema(tmp_path):
    """Give this module its own database.

    The endpoint reports the first workspace's numbers, so sharing the suite's
    database would let another test's seed become the fixture asserted here -
    and wiping the shared database trips foreign keys owned by other modules.
    """
    original = os.environ.get("LOCALREACH_DB")
    os.environ["LOCALREACH_DB"] = str(tmp_path / "coverage.db")
    config.reset_settings_cache()
    db.init_db()
    try:
        yield
    finally:
        # Restore the environment *and* the cache that depends on it, so the
        # next module's tests do not inherit a database that no longer exists.
        if original is None:
            os.environ.pop("LOCALREACH_DB", None)
        else:
            os.environ["LOCALREACH_DB"] = original
        config.reset_settings_cache()


@pytest.fixture(autouse=True)
def _clean_settings(monkeypatch):
    """Every test starts from the default install: only the keyless extractor."""
    monkeypatch.delenv("ENRICHMENT_PROVIDERS", raising=False)
    config.reset_settings_cache()
    yield
    config.reset_settings_cache()


class NeedsKey(EnrichProvider):
    """Enabled, but it cannot run - the shape that must never read as 0 found."""

    name = "needs_key"
    label = "Needs an API key"
    keyless = False
    default_enabled = True

    def configured(self) -> bool:
        return False

    def why_unavailable(self) -> str:
        return "no API key set"

    def enrich(self, ctx: EnrichContext) -> EnrichResult:  # pragma: no cover - never runs
        raise AssertionError("an unavailable provider must not be called")


def _seed():
    """One workspace, two campaigns, five prospects: 1 email-only, 1 phone-only,
    1 both, 1 neither-but-looked, 1 neither-and-never-looked."""
    now = utcnow()
    conn = db.connect()
    try:
        ws = new_id()
        client = new_id()
        conn.execute(
            "INSERT INTO workspaces (id,name,slug,physical_address,created_at) VALUES (?,?,?,?,?)",
            (ws, "Cyberal", "cyberal", "1 Main St", now))
        conn.execute(
            "INSERT INTO businesses (id,name,city,state,source,created_at,updated_at)"
            " VALUES (?,?,?,?,?,?,?)", (client, "Client Co", "Lowell", "OH", "manual", now, now))

        campaigns = {}
        for key, name in (("a", "Alpha"), ("b", "Beta")):
            cid = new_id()
            campaigns[key] = cid
            conn.execute(
                "INSERT INTO campaigns (id,workspace_id,client_business_id,name,created_at,updated_at)"
                " VALUES (?,?,?,?,?,?)", (cid, ws, client, name, now, now))

        def business(name, attempted=None):
            bid = new_id()
            conn.execute(
                "INSERT INTO businesses (id,name,city,state,source,created_at,updated_at,enrich_attempted_at)"
                " VALUES (?,?,?,?,?,?,?,?)", (bid, name, "Lowell", "OH", "osm", now, now, attempted))
            return bid

        def prospect(campaign_key, bid, score=80):
            pid = new_id()
            conn.execute(
                "INSERT INTO campaign_prospects (id,campaign_id,workspace_id,business_id,score,"
                "classification,status,signal_count,created_at,updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (pid, campaigns[campaign_key], ws, bid, score, "excellent", "new", 0, now, now))
            return pid

        def contact(bid, email=None, email_source=None, source="unknown", phone=None,
                    phone_source="unknown"):
            conn.execute(
                "INSERT INTO contacts (id,business_id,email,email_source,source,phone,"
                "phone_source,created_at) VALUES (?,?,?,?,?,?,?,?)",
                (new_id(), bid, email, email_source, source, phone, phone_source, now))

        both = business("Has both")
        contact(both, email="a@both.test", email_source="website", source="website",
                phone="+17405550101", phone_source="tel_link")
        prospect("a", both)

        email_only = business("Email only")
        contact(email_only, email="b@emailonly.test", email_source="csv", source="csv")
        prospect("a", email_only)

        looked = business("Looked, found nothing", attempted=now)
        prospect("a", looked)

        phone_only = business("Phone only")
        contact(phone_only, phone="7405550102", phone_source="website_text", source="website")
        prospect("b", phone_only)

        never = business("Never looked")
        prospect("b", never)

        conn.commit()
        return {"ws": ws, "campaigns": campaigns}
    finally:
        conn.close()


def _coverage(**params):
    r = c.get("/api/discovery/enrichment/coverage", params=params)
    assert r.status_code == 200, r.text
    return r.json()


# --- the partition ---------------------------------------------------------- #

def test_buckets_partition_the_prospects_exactly_once():
    _seed()
    d = _coverage()
    t = d["totals"]

    assert t["prospects"] == 5
    assert t["with_email"] == 2
    assert t["with_phone"] == 2

    b = t["buckets"]
    assert b == {"email_only": 1, "phone_only": 1, "both": 1, "neither": 2}
    # The point of the partition: nobody is double counted when they have both,
    # and nothing is double subtracted when they have neither.
    assert sum(b.values()) == t["prospects"]
    assert t["neither"] == b["neither"]
    assert d["contactable"] == t["prospects"] - t["neither"] == 3
    assert d["contactable_pct"] == 60.0


def test_percentages_are_computed_server_side_and_sum_to_one_hundred():
    _seed()
    t = _coverage()["totals"]
    pct = t["pct"]

    assert set(pct) == {"email_only", "phone_only", "both", "neither"}
    assert pct == {"email_only": 20.0, "phone_only": 20.0, "both": 20.0, "neither": 40.0}
    assert round(sum(pct.values()), 1) == 100.0


def test_percentages_still_sum_to_one_hundred_when_they_do_not_divide():
    """Three prospects in four buckets rounds to 99.9. It must not be published."""
    _seed()
    d = _coverage(campaign_id=_seed_campaign("Alpha"))
    pct = d["totals"]["pct"]

    assert d["totals"]["prospects"] == 3
    assert round(sum(pct.values()), 1) == 100.0, pct
    # Each share is still within a tenth of the true value; only the residual
    # was reassigned, not the whole percentage.
    for name, count in d["totals"]["buckets"].items():
        assert abs(pct[name] - 100.0 * count / 3) <= 0.1


def _seed_campaign(key):
    conn = db.connect()
    try:
        return conn.execute("SELECT id FROM campaigns WHERE name=?", (key,)).fetchone()["id"]
    finally:
        conn.close()


def test_neither_is_split_by_whether_we_looked():
    """"We looked and the site had nothing" and "we never looked" need
    different actions, so they cannot share one number silently."""
    _seed()
    t = _coverage()["totals"]

    assert t["neither"] == 2
    assert t["neither_attempted"] == 1
    assert t["neither_unattempted"] == 1
    assert t["neither_attempted"] + t["neither_unattempted"] == t["neither"]


# --- per campaign ---------------------------------------------------------- #

def test_each_campaign_slice_sums_back_to_the_whole():
    _seed()
    d = _coverage()

    by = {row["name"]: row for row in d["by_campaign"]}
    assert set(by) == {"Alpha", "Beta"}
    assert by["Alpha"]["prospects"] == 3
    assert by["Beta"]["prospects"] == 2
    assert sum(row["prospects"] for row in by.values()) == d["totals"]["prospects"]

    for row in d["by_campaign"]:
        assert sum(row["buckets"].values()) == row["prospects"], row
        assert round(sum(row["pct"].values()), 1) == 100.0, row

    assert by["Alpha"]["buckets"] == {"email_only": 1, "phone_only": 0, "both": 1, "neither": 1}
    assert by["Beta"]["buckets"] == {"email_only": 0, "phone_only": 1, "both": 0, "neither": 1}


def test_a_campaign_filter_narrows_totals_and_leaves_the_partition_intact():
    _seed()
    alpha = _seed_campaign("Alpha")
    d = _coverage(campaign_id=alpha)

    assert d["campaign_id"] == alpha
    assert d["totals"]["prospects"] == 3
    assert d["contactable"] == 2
    assert sum(d["totals"]["buckets"].values()) == 3
    assert [row["name"] for row in d["by_campaign"]] == ["Alpha"]


def test_an_unknown_campaign_is_a_404_not_an_empty_report():
    _seed()
    r = c.get("/api/discovery/enrichment/coverage", params={"campaign_id": "nope"})
    assert r.status_code == 404


# --- per provider ---------------------------------------------------------- #

def test_providers_report_what_they_can_be_credited_with():
    _seed()
    rows = {row["name"]: row for row in _coverage()["providers"]}

    assert set(rows) == {"website"}
    website = rows["website"]
    assert website["enabled"] is True
    assert website["status"] == "available"
    assert website["unavailable_reason"] == ""
    # The phone written from a tel: link, and the email from the page body.
    # The CSV-sourced email belongs to no provider and is credited to none.
    assert website["found"] == 2


def test_an_unavailable_provider_shows_its_reason_instead_of_a_zero(monkeypatch):
    _seed()
    monkeypatch.setattr(
        enrich_registry, "PROVIDERS",
        [enrich_registry.WebsiteExtractor(), NeedsKey()])

    rows = {row["name"]: row for row in _coverage()["providers"]}
    needs_key = rows["needs_key"]

    assert needs_key["enabled"] is True
    assert needs_key["status"] == "unavailable"
    assert needs_key["unavailable_reason"] == "no API key set"
    # None, not 0: the provider never looked, so it has no finding to report.
    assert needs_key["found"] is None


def test_a_disabled_provider_is_unavailable_not_a_zero_finding(monkeypatch):
    _seed()

    class Off(EnrichProvider):
        name = "off"
        label = "Switched off"
        default_enabled = False

        def enrich(self, ctx: EnrichContext) -> EnrichResult:  # pragma: no cover
            raise AssertionError("must not run")

    monkeypatch.setattr(enrich_registry, "PROVIDERS",
                        [enrich_registry.WebsiteExtractor(), Off()])

    off = {row["name"]: row for row in _coverage()["providers"]}["off"]
    assert off["enabled"] is False
    assert off["status"] == "unavailable"
    assert off["unavailable_reason"] == "not_enabled"
    assert off["found"] is None


def test_an_available_provider_with_nothing_attributable_reports_zero():
    """Zero and "did not run" are different answers and must stay different."""
    _seed()
    conn = db.connect()
    try:
        # Strip the provenance the extractor's finds are credited with.
        conn.execute("UPDATE contacts SET email_source=NULL, source='unknown', phone_source='unknown'")
        conn.commit()
    finally:
        conn.close()

    website = {row["name"]: row for row in _coverage()["providers"]}["website"]
    assert website["status"] == "available"
    assert website["unavailable_reason"] == ""
    assert website["found"] == 0


# --- an empty install does not divide by zero ------------------------------ #

def test_no_prospects_reports_zeros_rather_than_dividing_by_zero():
    now = utcnow()
    conn = db.connect()
    try:
        conn.execute(
            "INSERT INTO workspaces (id,name,slug,physical_address,created_at) VALUES (?,?,?,?,?)",
            (new_id(), "Empty", "empty", "1 Main St", now))
        conn.commit()
    finally:
        conn.close()

    d = _coverage()
    assert d["totals"]["prospects"] == 0
    assert d["totals"]["pct"] == {"email_only": 0.0, "phone_only": 0.0, "both": 0.0, "neither": 0.0}
    assert d["contactable"] == 0
    assert d["contactable_pct"] == 0.0
    assert d["by_campaign"] == []


# --- the legacy number keeps working, and stops lying about why ------------ #

def test_discovery_stats_still_answers_and_says_what_its_percentage_means():
    _seed()

    r = c.get("/api/discovery/stats")
    assert r.status_code == 200, r.text
    totals = r.json()["totals"]

    assert totals["discovered"] == 5
    # Phone coverage only - 2 of 5 - and the coverage endpoint is where the
    # operator gets the rest of the picture.
    assert totals["has_phone"] == 2
    assert totals["contact_completeness"] == 40.0
    assert totals["high"] == 5
