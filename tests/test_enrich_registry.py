"""The enrichment registry must never lie about coverage.

Three states have to stay distinguishable all the way into the API payload:
enabled and searching, enabled and finding nothing, and not enabled at all.
The tests below pin each one, plus the rule that a provider blowing up cannot
take the rest of the pass down with it.
"""

import os

import pytest
from fastapi.testclient import TestClient

from app import audit, config, db
from app.db import new_id, utcnow
from app.main import app
from app.sources import enrich_registry
from app.sources.base import EnrichContext, EnrichProvider, EnrichResult

AUTH = {"Authorization": f"Bearer {os.environ['API_TOKEN']}"}
c = TestClient(app, headers=AUTH)

SITE = "https://lowellexcavating.test/"
HTML = (
    "<html><head><title>Lowell Excavating</title></head><body>"
    "<p>Owner: TJ Flowers</p>"
    '<p>Email <a href="mailto:tj@lowellexcavating.test">tj@lowellexcavating.test</a></p>'
    '<p>Call <a href="tel:7406014482">(740) 601-4482</a></p>'
    "</body></html>"
)


def _page(url=SITE, status=200, text=HTML, error=None):
    return audit.Page(url=url, status=status, text=text, error=error)


def _fetcher(page=None):
    def _fetch(url: str) -> audit.Page:
        return page if page is not None else _page(url=url)
    return _fetch


@pytest.fixture(autouse=True)
def _clean_settings(monkeypatch):
    """Every test starts from the default install: no paid provider opted in."""
    monkeypatch.delenv("ENRICHMENT_PROVIDERS", raising=False)
    config.reset_settings_cache()
    yield
    config.reset_settings_cache()


@pytest.fixture(autouse=True)
def _schema():
    db.init_db()
    yield


class FakePaid(EnrichProvider):
    """A paid provider shape: off unless named, and it counts when it runs."""

    name = "fake_paid"
    label = "Fake paid provider"

    def __init__(self):
        self.calls = 0

    def enrich(self, ctx: EnrichContext) -> EnrichResult:
        self.calls += 1
        return EnrichResult(reason="not_found", site_url=ctx.website)


class Exploding(FakePaid):
    name = "exploding"
    label = "Exploding provider"

    def enrich(self, ctx: EnrichContext) -> EnrichResult:
        self.calls += 1
        raise RuntimeError("vendor returned HTTP 500")


class NeedsKey(FakePaid):
    name = "needs_key"
    label = "Needs an API key"

    def configured(self) -> bool:
        return False

    def why_unavailable(self) -> str:
        return "no API key set"


# --- registry state ------------------------------------------------------- #

def test_default_install_enables_only_the_keyless_website_extractor():
    rows = {row["name"]: row for row in enrich_registry.describe()}

    assert rows["website"]["enabled"] is True
    assert rows["website"]["keyless"] is True
    assert rows["website"]["status"] == "available"
    assert rows["website"]["reason"] == ""

    paid = [row for row in rows.values() if not row["keyless"]]
    assert paid == [], "the default install must ship with zero paid providers"


def test_a_provider_is_off_until_config_names_it(monkeypatch):
    provider = FakePaid()
    monkeypatch.setattr(enrich_registry, "PROVIDERS", [enrich_registry.WebsiteExtractor(), provider])

    row = {r["name"]: r for r in enrich_registry.describe()}[provider.name]
    assert row["enabled"] is False
    assert row["status"] == "unavailable"
    assert row["reason"] == "not_enabled"

    monkeypatch.setenv("ENRICHMENT_PROVIDERS", "fake_paid")
    config.reset_settings_cache()

    row = {r["name"]: r for r in enrich_registry.describe()}[provider.name]
    assert row["enabled"] is True
    assert row["status"] == "available"
    assert row["reason"] == ""


def test_an_opted_in_provider_without_configuration_says_why(monkeypatch):
    provider = NeedsKey()
    monkeypatch.setenv("ENRICHMENT_PROVIDERS", "needs_key")
    config.reset_settings_cache()
    monkeypatch.setattr(enrich_registry, "PROVIDERS", [provider])

    row = enrich_registry.describe()[0]
    assert row["enabled"] is True
    assert row["status"] == "unavailable"
    assert row["reason"] == "no API key set"


# --- the distinction that matters ----------------------------------------- #

def test_a_disabled_provider_is_not_run_and_is_not_reported_as_zero(monkeypatch):
    provider = FakePaid()
    monkeypatch.setattr(enrich_registry, "PROVIDERS", [provider])

    result, report = enrich_registry.run(EnrichContext(website=SITE, fetch=_fetcher()))

    assert provider.calls == 0, "a disabled provider must not be called at all"
    assert report["skipped"] == [
        {"name": "fake_paid", "status": "unavailable", "reason": "not_enabled"}
    ]
    assert report["providers"] == []
    assert result.reason == "not_found"
    assert "zero" not in str(report["skipped"]).lower()
    assert "returned" not in report["skipped"][0]


def test_an_erroring_provider_is_unavailable_and_the_pass_continues(monkeypatch):
    broken = Exploding()
    monkeypatch.setenv("ENRICHMENT_PROVIDERS", "exploding")
    config.reset_settings_cache()
    monkeypatch.setattr(
        enrich_registry, "PROVIDERS", [broken, enrich_registry.WebsiteExtractor()]
    )

    result, report = enrich_registry.run(
        EnrichContext(website=SITE, fetch=_fetcher()), providers=enrich_registry.PROVIDERS
    )

    status = {row["name"]: row for row in report["providers"]}
    assert status["exploding"]["status"] == "unavailable"
    assert "RuntimeError" in status["exploding"]["reason"]
    assert "vendor returned HTTP 500" in status["exploding"]["reason"]

    # The website extractor still ran, and its findings survived.
    assert status["website"]["status"] == "available"
    assert result.found is True
    assert result.emails[0]["email"] == "tj@lowellexcavating.test"
    assert report["errors"] == ["exploding: RuntimeError: vendor returned HTTP 500"]


def test_enabled_provider_that_finds_nothing_is_available_not_unavailable(monkeypatch):
    empty = FakePaid()
    monkeypatch.setenv("ENRICHMENT_PROVIDERS", "fake_paid")
    config.reset_settings_cache()
    monkeypatch.setattr(enrich_registry, "PROVIDERS", [empty])

    _, report = enrich_registry.run(EnrichContext(website=SITE, fetch=_fetcher()))

    row = report["providers"][0]
    assert row["status"] == "available"
    assert row["reason"] == "not_found"
    assert row["emails"] == 0


# --- the built-in extractor ----------------------------------------------- #

def test_website_extractor_returns_evidenced_facts_with_one_fetch():
    result = enrich_registry.WebsiteExtractor().enrich(
        EnrichContext(website=SITE, fetch=_fetcher())
    )

    assert result.reason == "found"
    assert result.requests == 1
    assert result.emails[0]["email"] == "tj@lowellexcavating.test"
    assert result.emails[0]["source_url"] == SITE
    assert result.phones[0]["phone"].endswith("4482")
    assert result.owner["name"] == "TJ Flowers"


def test_website_extractor_without_a_website_is_not_found_with_a_reason():
    result = enrich_registry.WebsiteExtractor().enrich(EnrichContext(website=""))

    assert result.reason == "not_found"
    assert result.detail == "no website on file"
    assert result.requests == 0


# --- the API payload ------------------------------------------------------ #

def test_coverage_endpoint_reports_the_default_install_verbatim():
    response = c.get("/api/discovery/enrichment/providers")
    assert response.status_code == 200, response.text

    body = response.json()
    rows = {row["name"]: row for row in body["providers"]}
    assert rows["website"] == {
        "name": "website",
        "label": "Business website (built-in)",
        "keyless": True,
        "enabled": True,
        "status": "available",
        "reason": "",
    }
    assert body["enabled"] == ["website"]
    assert body["unavailable"] == []
    assert body["candidates"], "licensing candidates are recorded, not integrated"
    assert {row["name"] for row in body["candidates"]}.isdisjoint(rows)
    assert "never a source that returned zero results" in body["note"]


def test_coverage_endpoint_carries_not_enabled_through(monkeypatch):
    monkeypatch.setattr(
        enrich_registry,
        "PROVIDERS",
        [enrich_registry.WebsiteExtractor(), FakePaid()],
    )
    body = c.get("/api/discovery/enrichment/providers").json()

    row = {r["name"]: r for r in body["providers"]}["fake_paid"]
    assert row["status"] == "unavailable"
    assert row["reason"] == "not_enabled"
    assert {"name": "fake_paid", "reason": "not_enabled"} in body["unavailable"]


def test_find_email_payload_separates_erroring_provider_from_zero_results(monkeypatch):
    """The API must carry the difference: broken provider, plus a real email."""
    conn = db.connect()
    row = conn.execute("SELECT id FROM workspaces LIMIT 1").fetchone()
    if row:
        ws = row[0]
    else:
        ws = new_id()
        conn.execute(
            "INSERT INTO workspaces (id, name, slug, physical_address, created_at)"
            " VALUES (?,?,?,?,?)",
            (ws, "EnrichRegistry", f"er-{new_id()[:8]}", "1 Test St", utcnow()),
        )
    client = new_id()
    campaign = new_id()
    biz = new_id()
    pid = new_id()
    now = utcnow()
    conn.execute(
        "INSERT INTO businesses (id, name, website, domain, source, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?)",
        (client, "Client Co", "", "", "manual", now, now),
    )
    conn.execute(
        "INSERT INTO campaigns (id, workspace_id, client_business_id, name, status,"
        " min_score, max_prospects, search_depth, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        (campaign, ws, client, "Registry Test", "draft", 60, 50, "standard", now, now),
    )
    conn.execute(
        "INSERT INTO businesses (id, name, website, domain, source, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?)",
        (biz, "Lowell Excavating", SITE, "lowellexcavating.test", "manual", now, now),
    )
    conn.execute(
        "INSERT INTO campaign_prospects (id, campaign_id, workspace_id, business_id,"
        " signal_count, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
        (pid, campaign, ws, biz, 0, "new", now, now),
    )
    conn.commit()
    conn.close()

    try:
        monkeypatch.setenv("ENRICHMENT_PROVIDERS", "exploding")
        config.reset_settings_cache()
        monkeypatch.setattr(
            enrich_registry, "PROVIDERS", [Exploding(), enrich_registry.WebsiteExtractor()]
        )
        monkeypatch.setattr(audit, "fetch", _fetcher())

        resp = c.get(f"/api/discovery/prospects/{pid}/find-email")
        assert resp.status_code == 200, resp.text
        body = resp.json()

        assert [e["email"] for e in body["emails"]] == ["tj@lowellexcavating.test"]
        rows = {row["name"]: row for row in body["providers"]}
        assert rows["exploding"]["status"] == "unavailable"
        assert rows["exploding"]["reason"] == "RuntimeError: vendor returned HTTP 500"
        assert rows["website"]["status"] == "available"
        assert rows["website"]["reason"] == "found"
        assert body["skipped"] == []
    finally:
        conn = db.connect()
        conn.execute("DELETE FROM campaign_prospects WHERE id=?", (pid,))
        conn.execute("DELETE FROM campaigns WHERE id=?", (campaign,))
        conn.execute("DELETE FROM businesses WHERE id IN (?,?)", (client, biz))
        conn.commit()
        conn.close()


def test_enrichment_provider_status_is_authenticated():
    anon = TestClient(app)
    assert anon.get("/api/discovery/enrichment/providers").status_code == 401
