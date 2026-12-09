"""An address we cannot point at is an address we must not send to.

The funnel stalls because prospects have no email, and the tempting fix —
guessing `firstname@domain`, or scraping every string with an `@` in it — is
how an outreach tool starts mailing strangers and burning a domain. These
tests pin the opposite behaviour: only addresses the business itself printed
on a page we fetched come back, each with the URL and the snippet that proves
it, and every "no" path returns `not_found` instead of an exception or a
fabricated address.
"""
from __future__ import annotations

import os
import uuid

import httpx
import pytest
from fastapi.testclient import TestClient

from app import audit, enrich
from app.db import connect, init_db, new_id, utcnow
from app.main import app

AUTH = {"Authorization": f"Bearer {os.environ['API_TOKEN']}"}
c = TestClient(app, headers=AUTH)

SITE = "https://lowellexcavating.test/"
DOMAIN = "lowellexcavating.test"


@pytest.fixture(autouse=True)
def _schema():
    init_db()
    yield


def _page(url=SITE, status=200, text="", error=None):
    return audit.Page(url=url, status=status, text=text, error=error)


def _fetcher(page_or_error):
    """A `audit.fetch` stand-in that returns one page or raises."""
    def _fetch(url: str) -> audit.Page:
        if isinstance(page_or_error, Exception):
            raise page_or_error
        return page_or_error
    return _fetch


# --- mailto -----------------------------------------------------------------

def test_mailto_link_is_found_with_its_source_and_snippet():
    html = ('<p>Questions? <a href="mailto:office@' + DOMAIN + '?subject=Quote">'
            'Email our office</a></p>')
    result = enrich.find_email(html, SITE)

    assert result["reason"] == "found"
    assert [e["email"] for e in result["emails"]] == [f"office@{DOMAIN}"]
    found = result["emails"][0]
    assert found["source_url"] == SITE          # evidence: which page
    assert "mailto:office@" in found["snippet"]  # evidence: what matched
    assert found["found_in"] == "mailto"
    # `?subject=` must not end up in the address.
    assert "?" not in found["email"]


def test_percent_encoded_mailto_is_decoded():
    html = f'<a href="mailto:info%40{DOMAIN}">Write us</a>'
    result = enrich.find_email(html, SITE)
    assert [e["email"] for e in result["emails"]] == [f"info@{DOMAIN}"]


# --- plain text -------------------------------------------------------------

def test_plain_text_address_is_found():
    html = f"<p>Call Jane Smith any time: jane.smith@{DOMAIN}</p>"
    result = enrich.find_email(html, SITE)

    assert [e["email"] for e in result["emails"]] == [f"jane.smith@{DOMAIN}"]
    assert result["emails"][0]["found_in"] == "text"
    assert result["emails"][0]["source_url"] == SITE


def test_the_same_address_twice_is_one_result_and_mailto_wins():
    html = (f'<a href="mailto:office@{DOMAIN}">Mail</a>'
            f"<p>or write to office@{DOMAIN}</p>")
    result = enrich.find_email(html, SITE)

    assert len(result["emails"]) == 1
    assert result["emails"][0]["found_in"] == "mailto"


# --- obfuscation ------------------------------------------------------------

def test_obfuscated_at_and_dot_markers_are_understood():
    html = (f"<p>Reach the office at office [at] lowellexcavating [dot] test "
            "for estimates.</p>")
    result = enrich.find_email(html, SITE)

    assert [e["email"] for e in result["emails"]] == [f"office@{DOMAIN}"]
    found = result["emails"][0]
    assert found["found_in"] == "obfuscated"
    assert "[at]" in found["snippet"]


def test_bare_prose_at_is_not_an_address():
    # "stop by at the yard dot com" is a sentence, not an obfuscated mailbox.
    result = enrich.find_email("<p>Stop by at the yard dot com</p>", SITE)
    assert result["reason"] == "not_found"
    assert result["emails"] == []


# --- dead ends --------------------------------------------------------------

def test_image_filename_is_not_an_email():
    html = ('<img src="/assets/logo@2x.png" alt="logo">'
            '<div style="background:url(/img/sprite@2x.webp)"></div>')
    result = enrich.find_email(html, SITE)
    assert result["reason"] == "not_found"
    assert result["emails"] == []


def test_noreply_and_placeholder_domains_are_ignored():
    html = ("<p>noreply@example.com / info@example.com / "
            "no-reply@lowellexcavating.test</p>")
    result = enrich.find_email(html, SITE)
    assert result["reason"] == "not_found"


def test_analytics_and_builder_hosts_are_ignored():
    html = ("<script>dsn: 'https://abc123@sentry.io/42'</script>"
            "<img src=\"https://static.wixstatic.com/x@2x.png\">")
    result = enrich.find_email(html, SITE)
    assert result["reason"] == "not_found"


# --- role addresses ---------------------------------------------------------

def test_role_addresses_are_kept_but_flagged():
    html = (f'<a href="mailto:info@{DOMAIN}">info</a>'
            f'<a href="mailto:ryan@{DOMAIN}">ryan</a>')
    result = enrich.find_email(html, SITE)
    by_email = {e["email"]: e for e in result["emails"]}

    assert by_email[f"info@{DOMAIN}"]["role_address"] is True
    assert by_email[f"ryan@{DOMAIN}"]["role_address"] is False
    # Same vocabulary `check_send` uses, not a parallel list.
    from app.compliance import is_role_address
    assert by_email[f"info@{DOMAIN}"]["role_address"] == is_role_address(f"info@{DOMAIN}")


# --- nothing is guessed -----------------------------------------------------

def test_a_page_with_no_address_returns_not_found_and_nothing_else():
    result = enrich.find_email("<html><body>Call us: 740-555-0100</body></html>", SITE)
    assert result == {"emails": [], "reason": "not_found", "site_url": SITE,
                      "detail": "no email address found on the page"}
    # No `firstname@domain` fallback anywhere in the result.
    assert "ryan@" not in str(result)


# --- fetching ---------------------------------------------------------------

def test_timeout_yields_not_found_not_an_exception():
    result = enrich.find_email_on_site(
        "lowellexcavating.test", _fetch=_fetcher(httpx.ReadTimeout("timed out")))
    assert result["emails"] == []
    assert result["reason"] == "not_found"
    assert "ReadTimeout" in result["detail"]


def test_an_error_page_yields_not_found():
    result = enrich.find_email_on_site(
        "lowellexcavating.test",
        _fetch=_fetcher(_page(error="ConnectTimeout: 8s")))
    assert result["reason"] == "not_found"
    assert result["detail"] == "ConnectTimeout: 8s"


def test_https_failure_falls_back_to_http_then_finds_the_address():
    html = f'<a href="mailto:office@{DOMAIN}">mail</a>'

    def _fetch(url: str) -> audit.Page:
        if url.startswith("https://"):
            return _page(url=url, status=0, error="ConnectError: ssl")
        return _page(url=url, text=html)

    result = enrich.find_email_on_site(DOMAIN, _fetch=_fetch)
    assert [e["email"] for e in result["emails"]] == [f"office@{DOMAIN}"]
    assert result["site_url"] == f"http://{DOMAIN}"


def test_a_business_with_no_website_is_not_found():
    result = enrich.find_email_on_site("")
    assert result["reason"] == "not_found"
    assert result["detail"] == "no website on file"


def test_the_page_that_was_actually_read_is_the_evidence_url():
    # A redirect (apex -> www) must not make the evidence point at a URL the
    # human cannot open; the final URL from the fetch is what gets cited.
    final = "https://www.lowellexcavating.test/contact"
    page = _page(url=final, text=f"<p>office@{DOMAIN}</p>")
    result = enrich.find_email_on_site(DOMAIN, _fetch=_fetcher(page))
    assert result["emails"][0]["source_url"] == final


# --- the stage is exposed ---------------------------------------------------

def test_the_endpoint_is_mounted_read_only_and_404s_for_a_known_less_prospect():
    # Included routers are not flattened onto `app.routes` in this FastAPI
    # version, so the published schema is the honest place to look.
    assert "/api/discovery/prospects/{pid}/find-email" in app.openapi()["paths"]

    assert c.get("/api/discovery/prospects/does-not-exist/find-email").status_code == 404


def test_the_endpoint_returns_evidence_for_a_real_prospect(monkeypatch):
    conn = connect()
    ws = new_id()
    client = new_id()
    campaign = new_id()
    biz = new_id()
    pid = new_id()
    now = utcnow()
    try:
        conn.execute(
            "INSERT INTO workspaces (id, name, slug, physical_address, daily_send_cap, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (ws, "EnrichTest", f"enrich-{uuid.uuid4().hex[:8]}", "1 Test St", 40, now))
        conn.execute(
            "INSERT INTO businesses (id, name, website, domain, source, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (client, "Enrich Test Client", "", "", "manual", now, now))
        conn.execute(
            "INSERT INTO campaigns (id, workspace_id, client_business_id, name, status,"
            " min_score, max_prospects, search_depth, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (campaign, ws, client, "Enrich Test", "draft", 60, 50, "standard", now, now))
        conn.execute(
            "INSERT INTO businesses (id, name, website, domain, source, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (biz, "Lowell Excavating", f"https://{DOMAIN}", DOMAIN, "manual", now, now))
        conn.execute(
            "INSERT INTO campaign_prospects (id, campaign_id, workspace_id, business_id,"
            " signal_count, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (pid, campaign, ws, biz, 0, "new", now, now))
        conn.commit()

        monkeypatch.setattr(
            enrich.audit, "fetch",
            _fetcher(_page(text=f'<a href="mailto:office@{DOMAIN}">Email</a>')))

        resp = c.get(f"/api/discovery/prospects/{pid}/find-email")
        assert resp.status_code == 200
        body = resp.json()
        assert body["business"] == "Lowell Excavating"
        assert [e["email"] for e in body["emails"]] == [f"office@{DOMAIN}"]
        assert body["emails"][0]["source_url"] == SITE
        assert body["emails"][0]["role_address"] is True

        # Read-only: nothing was written to the prospect or business rows.
        assert conn.execute(
            "SELECT status FROM campaign_prospects WHERE id=?", (pid,)).fetchone()[0] == "new"
        assert conn.execute(
            "SELECT email FROM contacts WHERE business_id=?", (biz,)).fetchall() == []
    finally:
        conn.execute("DELETE FROM campaign_prospects WHERE id=?", (pid,))
        conn.execute("DELETE FROM campaigns WHERE id=?", (campaign,))
        conn.execute("DELETE FROM businesses WHERE id IN (?,?)", (client, biz))
        conn.execute("DELETE FROM workspaces WHERE id=?", (ws,))
        conn.commit()
        conn.close()
