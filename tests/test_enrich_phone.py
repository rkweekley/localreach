"""Phone numbers and owner names, with evidence (LR-03).

A call step is only as good as the number on it. Discovery hands us a business
name and a website; a human then has to dial somebody who can say yes. Two
things can go wrong that an email address never could:

* the digits are not a phone number - a date, a price, an order id, a fake
  555-01xx
* the name belongs to nobody - the company read as a person, or a surname
  invented from the domain

So both extractors obey the same rule as the email one: evidence or nothing.
Every number carries the page that printed it and the sentence it came from,
the ledger records the extraction method (``tel_link`` / ``website_text``),
and a page with no number stores nothing at all.

``find_phones`` and ``find_owner_name`` are pure over already-fetched HTML so
the rules can be tested without a network; ``check_contact_page`` is the fetch
wrapper and ``store_contact_phone`` is the write path through the LR-01 ledger.
"""

import os

import pytest
from fastapi.testclient import TestClient

from app import audit, enrich
from app.db import connect, init_db, new_id, utcnow
from app.main import app

AUTH = {"Authorization": f"Bearer {os.environ['API_TOKEN']}"}
c = TestClient(app, headers=AUTH)

SITE = "https://lowellexcavating.test/"
DOMAIN = "lowellexcavating.test"

# A real Lowell, Ohio number shape: 740 area code, 601 exchange.
NUMBER = "+17406014482"


@pytest.fixture(autouse=True)
def _schema():
    init_db()
    yield


@pytest.fixture(scope="module", autouse=True)
def _teardown():
    """Leave the shared test database as we found it (everything is ``ph-``)."""
    yield
    conn = connect()
    try:
        conn.execute("DELETE FROM contacts WHERE business_id LIKE 'ph-%'")
        conn.execute("DELETE FROM businesses WHERE id LIKE 'ph-%'")
        conn.commit()
    finally:
        conn.close()


def _page(url=SITE, status=200, text="", error=None):
    return audit.Page(url=url, status=status, text=text, error=error)


def _fetcher(page_or_error):
    """A `audit.fetch` stand-in that returns one page or raises."""
    def _fetch(url: str) -> audit.Page:
        if isinstance(page_or_error, Exception):
            raise page_or_error
        return page_or_error
    return _fetch


def _business(conn, bid="ph-biz"):
    if not conn.execute("SELECT 1 FROM businesses WHERE id = ?", (bid,)).fetchone():
        conn.execute(
            "INSERT INTO businesses (id, name, source, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (bid, "Phone Test Co", "csv", utcnow(), utcnow()),
        )
    return bid


def _contact(conn, **cols):
    cid = new_id()
    row = {
        "id": cid,
        "business_id": _business(conn),
        "email": f"ph-{cid[:8]}@phone-test.example",
        "created_at": utcnow(),
    }
    row.update(cols)
    conn.execute(
        f"INSERT INTO contacts ({', '.join(row)})"
        f" VALUES ({', '.join('?' for _ in row)})",
        list(row.values()),
    )
    conn.commit()
    return cid


def _row(conn, cid):
    return conn.execute("SELECT * FROM contacts WHERE id = ?", (cid,)).fetchone()


# --- tel: links -------------------------------------------------------------

def test_tel_link_is_found_and_normalised_to_e164():
    html = ('<p>Call the office: '
            f'<a href="tel:+17406014482">(740) 601-4482</a></p>')
    result = enrich.find_phones(html, SITE)

    assert result["reason"] == "found"
    assert result["site_url"] == SITE
    numbers = [p["phone"] for p in result["phones"]]
    assert numbers == [NUMBER]
    phone = result["phones"][0]
    assert phone["source_url"] == SITE, "a number with no page behind it is not evidence"
    assert phone["found_in"] == "tel_link"
    assert "740" in phone["snippet"], "the snippet has to show the digits it cites"


def test_tel_link_wins_over_the_same_number_in_text():
    html = ('<a href="tel:7406014482">740.601.4482</a> '
            '<span>740-601-4482</span>')
    phones = enrich.find_phones(html, SITE)["phones"]

    assert len(phones) == 1, "one number, one row"
    assert phones[0]["found_in"] == "tel_link"


# --- numbers printed as text ------------------------------------------------

@pytest.mark.parametrize("written", [
    "(740) 601-4482",
    "740-601-4482",
    "740.601.4482",
    "7406014482",
    "+1 740 601 4482",
    "1-740-601-4482",
])
def test_formatted_number_in_page_copy_is_found(written):
    html = f"<p>Call us today at {written} for a free estimate.</p>"
    result = enrich.find_phones(html, SITE)

    assert result["reason"] == "found", written
    assert result["phones"][0]["phone"] == NUMBER
    assert result["phones"][0]["found_in"] == "text"


def test_two_real_numbers_are_both_kept():
    html = ('<p>Shop: (740) 601-4482</p>'
            '<p>Cell: (740) 555-2424</p>')
    numbers = sorted(p["phone"] for p in enrich.find_phones(html, SITE)["phones"])

    assert numbers == ["+17405552424", NUMBER]


# --- the false positives that make a number worthless -----------------------

@pytest.mark.parametrize("html", [
    "<p>Installed price: 4500.00</p>",
    "<p>Order #7406014482 ships Tuesday.</p>",
    "<p>Invoice 7406014482 due on receipt.</p>",
    "<p>SKU 7406014482</p>",
    "<p>Total: $1,299.00</p>",
    "<p>Updated 12/09/2026</p>",
    "<p>Posted 2026-12-09</p>",
    "<p>Call the fictional office at (555) 010-4482</p>",
    "<p>Dial 411 for directory assistance.</p>",
    "<p>Emergency: 911</p>",
    "<p>Zip+4: 43138-1234</p>",
])
def test_obvious_false_positives_are_rejected(html):
    result = enrich.find_phones(html, SITE)

    assert result["phones"] == [], html
    assert result["reason"] == "not_found"
    assert result["detail"] == "no phone number found on the page"


def test_a_price_nearby_does_not_kill_a_real_number_elsewhere():
    html = ('<header><a href="tel:7406014482">(740) 601-4482</a></header>'
            '<footer><p>Copyright 2026. Estimating software from $1,299.00/yr</p></footer>')
    result = enrich.find_phones(html, SITE)

    assert [p["phone"] for p in result["phones"]] == [NUMBER]


def test_numbers_inside_scripts_are_not_phone_numbers():
    html = ('<script>var track = "7406014482";</script>'
            '<p>No number printed on this page.</p>')
    assert enrich.find_phones(html, SITE)["reason"] == "not_found"


def test_empty_page_reports_not_found_and_stores_nothing():
    result = enrich.find_phones("<html><body><h1>Coming soon</h1></body></html>", SITE)

    assert result == {
        "phones": [],
        "reason": "not_found",
        "site_url": SITE,
        "detail": "no phone number found on the page",
    }


# --- owner names ------------------------------------------------------------

def test_owner_sentence_gives_the_name_and_the_sentence():
    html = "<p>TJ Flowers is the owner of Ridgeline Excavation.</p>"
    result = enrich.find_owner_name(html)

    assert result["reason"] == "found"
    assert result["name"] == "TJ Flowers"
    assert result["role"] == "owner"
    assert "TJ Flowers is the owner" in result["evidence"]


def test_founder_byline_is_accepted():
    html = "<p>Founded by Maria Ruiz in 1998, we still answer our own phones.</p>"
    result = enrich.find_owner_name(html)

    assert result["name"] == "Maria Ruiz"
    assert result["role"] == "founder"


def test_role_label_before_the_name_is_accepted():
    result = enrich.find_owner_name("<div>Owner: TJ Flowers</div>")

    assert result["name"] == "TJ Flowers"
    assert result["role"] == "owner"


def test_company_name_is_not_a_person():
    """The failure this test exists for: reading the business as its owner."""
    for html in (
        "<p>Ridgeline Excavating is a family-run company serving Perry County.</p>",
        "<p>The owner of Ridgeline Excavation lives in the county.</p>",
        "<p>Owned and operated by Ridgeline Excavating LLC.</p>",
    ):
        result = enrich.find_owner_name(html)
        assert result["reason"] == "not_found", html
        assert result["name"] is None


def test_name_is_never_guessed_from_the_domain():
    """`find_owner_name` only sees HTML, so a domain cannot become a name."""
    html = f"<p>Welcome to {DOMAIN}. We dig. Call us.</p>"
    result = enrich.find_owner_name(html)

    assert result["reason"] == "not_found"
    assert result["name"] is None
    assert result["evidence"] == ""


def test_owner_without_a_name_reports_not_found():
    result = enrich.find_owner_name("<p>Our owner will call you back.</p>")

    assert result["reason"] == "not_found"
    assert result["detail"] == "no owner or founder statement on the page"


# --- fetch wrapper ----------------------------------------------------------

def test_check_contact_page_fetches_once_and_returns_both_facts():
    html = ('<a href="tel:7406014482">(740) 601-4482</a>'
            '<p>TJ Flowers is the owner of Ridgeline Excavation.</p>')
    calls = []

    def _fetch(url):
        calls.append(url)
        return _page(text=html)

    result = enrich.check_contact_page(DOMAIN, _fetch=_fetch)

    assert calls == [f"https://{DOMAIN}"], "a missing scheme is normalised, not guessed twice"
    assert result["phones"][0]["phone"] == NUMBER
    assert result["owner"]["name"] == "TJ Flowers"


def test_check_contact_page_turns_a_dead_site_into_not_found():
    result = enrich.check_contact_page(SITE, _fetch=_fetcher(TimeoutError("8s")))

    assert result["reason"] == "not_found"
    assert result["phones"] == []
    assert "TimeoutError" in result["detail"]


def test_check_contact_page_without_a_website_says_so():
    result = enrich.check_contact_page("", _fetch=_fetcher(_page()))

    assert result["detail"] == "no website on file"
    assert result["reason"] == "not_found"


# --- the LR-01 ledger -------------------------------------------------------

def test_found_phone_is_written_through_the_ledger():
    conn = connect()
    try:
        cid = _contact(conn)
        out = enrich.store_contact_phone(conn, cid, enrich.find_phones(
            '<a href="tel:+17406014482">call</a>', SITE))
        row = _row(conn, cid)
    finally:
        conn.close()

    assert out["stored"] is True
    assert row["phone"] == NUMBER
    assert row["phone_source"] == "tel_link"
    assert row["phone_url"] == SITE
    assert row["source"] == "tel_link", "the ledger names the extraction method"
    assert row["source_url"] == SITE
    assert row["confidence"] == 90
    assert row["verify_status"] == "unverified", "extraction is not verification"


def test_text_number_is_ledgered_as_website_text():
    conn = connect()
    try:
        cid = _contact(conn)
        enrich.store_contact_phone(
            conn, cid, enrich.find_phones("<p>Call 740-601-4482</p>", SITE))
        row = _row(conn, cid)
    finally:
        conn.close()

    assert row["phone"] == NUMBER
    assert row["source"] == "website_text"
    assert row["confidence"] == 80


def test_page_with_no_phone_stores_nothing_and_reports_not_found():
    conn = connect()
    try:
        cid = _contact(conn)
        result = enrich.check_contact_page(SITE, _fetch=_fetcher(
            _page(text="<p>Coming soon.</p>")))
        out = enrich.store_contact_phone(conn, cid, result)
        row = _row(conn, cid)
    finally:
        conn.close()

    assert out["stored"] is False
    assert out["reason"] == "not_found"
    assert row["phone"] is None
    assert row["phone_source"] == "unknown", "nothing was extracted, so nothing is claimed"
    assert row["phone_url"] is None
    assert row["source"] == "unknown"
    assert row["verify_status"] == "unverified"


def test_owner_only_page_records_the_statement_but_no_number():
    conn = connect()
    try:
        cid = _contact(conn)
        result = enrich.check_contact_page(SITE, _fetch=_fetcher(_page(
            text="<p>TJ Flowers is the owner of Ridgeline Excavation.</p>")))
        enrich.store_contact_phone(conn, cid, result)
        row = _row(conn, cid)
    finally:
        conn.close()

    assert result["reason"] == "not_found", "no number was printed on that page"
    assert result["owner"]["name"] == "TJ Flowers"
    assert row["phone"] is None
    assert row["full_name"] == "TJ Flowers"
    assert row["title"] == "owner"
    assert row["source"] == "owner_statement", "the ledger never claims a number nobody saw"


def test_a_human_entered_name_is_not_overwritten():
    conn = connect()
    try:
        cid = _contact(conn, full_name="Pat Owner")
        enrich.store_contact_phone(conn, cid, enrich.find_phones(
            '<a href="tel:7406014482">call</a>', SITE) | {
                "owner": enrich.find_owner_name(
                    "<p>TJ Flowers is the owner of Ridgeline Excavation.</p>")})
        row = _row(conn, cid)
    finally:
        conn.close()

    assert row["full_name"] == "Pat Owner"
    assert row["phone"] == NUMBER


def test_storing_on_a_missing_contact_raises_instead_of_dropping_data():
    conn = connect()
    try:
        with pytest.raises(KeyError):
            enrich.store_contact_phone(
                conn, "ph-does-not-exist",
                enrich.find_phones('<a href="tel:7406014482">call</a>', SITE))
    finally:
        conn.close()


def test_enrich_contact_phone_fetches_extracts_and_stores():
    html = ('<a href="tel:7406014482">(740) 601-4482</a>'
            '<p>TJ Flowers is the owner of Ridgeline Excavation.</p>')
    conn = connect()
    try:
        cid = _contact(conn)
        out = enrich.enrich_contact_phone(
            conn, cid, DOMAIN, _fetch=_fetcher(_page(text=html)))
        row = _row(conn, cid)
    finally:
        conn.close()

    assert out["stored"] is True
    assert row["phone"] == NUMBER
    assert row["full_name"] == "TJ Flowers"
    assert row["source"] == "tel_link"
