"""Tests for scripts/backfill_enrichment.py (LR-05).

The backfill's job is to reach prospects that were discovered before the email
and phone extractors existed, without re-crawling what already answered and
without inventing a contact. Every test here drives the real script with a fake
fetch: the suite never touches the network, and the assertions are about what
landed in the database and what the run printed.
"""
from __future__ import annotations

import importlib.util
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "backfill_enrichment.py"

sys.path.insert(0, str(ROOT))

import app.db as db  # noqa: E402
from app import audit  # noqa: E402
from app.sources import enrich_registry  # noqa: E402


def _load_script():
    spec = importlib.util.spec_from_file_location("backfill_enrichment", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


backfill = _load_script()


class FakeFetch:
    """One page per host, keyed by a substring of the URL.

    Mirrors app.audit.fetch's contract (Page with url/status/text/error) so the
    real extractors run unchanged, and records every URL so a test can prove a
    site was or was not crawled.
    """

    def __init__(self, pages: dict[str, str]):
        self.pages = pages
        self.calls: list[str] = []

    def __call__(self, url: str) -> audit.Page:
        self.calls.append(url)
        for fragment, html in self.pages.items():
            if fragment in url:
                return audit.Page(url=url, status=200, text=html)
        return audit.Page(url=url, status=404, text="")


@pytest.fixture()
def dbconn(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALREACH_DB", str(tmp_path / "backfill.db"))
    monkeypatch.setenv("DRY_RUN", "1")
    db.init_db()
    conn = db.connect()
    try:
        yield conn
    finally:
        conn.close()
        backfill.FETCH = None


def _seed(conn, *, name, website, campaign="Roofing", domain=None, score=80):
    """A workspace, a campaign and one already-discovered prospect."""
    ws, client, camp, biz = (db.new_id() for _ in range(4))
    now = db.utcnow()
    conn.execute(
        "INSERT INTO workspaces (id, name, slug, physical_address, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (ws, "WS", f"ws-{ws}", "1 Main St", now),
    )
    conn.execute(
        "INSERT INTO businesses (id, name, source, created_at, updated_at)"
        " VALUES (?, ?, 'manual', ?, ?)",
        (client, "Cyberal Solutions", now, now),
    )
    conn.execute(
        "INSERT INTO campaigns (id, workspace_id, client_business_id, name, created_at,"
        " updated_at) VALUES (?, ?, ?, ?, ?, ?)",
        (camp, ws, client, campaign, now, now),
    )
    conn.execute(
        "INSERT INTO businesses (id, name, website, domain, source, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, 'osm', ?, ?)",
        (biz, name, website, domain, now, now),
    )
    conn.execute(
        "INSERT INTO campaign_prospects (id, campaign_id, workspace_id, business_id,"
        " score, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (db.new_id(), camp, ws, biz, score, now, now),
    )
    conn.commit()
    return {"workspace": ws, "campaign": camp, "business": biz}


def _contacts(conn):
    return [
        dict(row)
        for row in conn.execute("SELECT * FROM contacts ORDER BY created_at")
    ]


def _business(conn, biz_id):
    return dict(conn.execute("SELECT * FROM businesses WHERE id = ?", (biz_id,)).fetchone())


PAGE = """<html><body>
<a href="mailto:jane@acme.test?subject=Quote">Email us</a>
<p>Acme Roofing was founded by Jane Smith in 1998.</p>
<a href="tel:+17402990142">Call</a>
</body></html>"""


def test_dry_run_writes_nothing_and_still_counts(dbconn, capsys):
    ids = _seed(dbconn, name="Acme Roofing", website="https://acme.test")
    fetch = FakeFetch({"acme.test": PAGE})
    backfill.FETCH = fetch

    assert backfill.main(["--dry-run"]) == 0

    out = capsys.readouterr().out
    assert "DRY RUN" in out
    assert "attempted=1 found=1 not_found=0 unavailable=0 skipped=0" in out
    assert fetch.calls, "the dry run should still look at the site"
    assert _contacts(dbconn) == [], "a dry run must not create contacts"
    row = _business(dbconn, ids["business"])
    assert row["enrich_attempted_at"] is None
    assert row["enriched_at"] is None


def test_stores_email_with_provenance(dbconn, capsys):
    ids = _seed(dbconn, name="Acme Roofing", website="https://acme.test")
    backfill.FETCH = FakeFetch({"acme.test": PAGE})

    assert backfill.main(["--limit", "5"]) == 0

    out = capsys.readouterr().out
    assert "attempted=1 found=1 not_found=0 unavailable=0 skipped=0" in out
    contacts = _contacts(dbconn)
    assert len(contacts) == 1
    contact = contacts[0]
    assert contact["business_id"] == ids["business"]
    assert contact["email"] == "jane@acme.test"
    assert contact["email_source"] == "website"
    assert contact["is_primary"] == 1
    # The LR-01 ledger: the value carries the page that printed it.
    assert contact["source"] == "website"
    assert contact["source_url"] and contact["source_url"].startswith("https://acme.test")
    assert contact["confidence"] == 80
    assert contact["verify_status"] == "unverified"
    # Phone and owner were on the same page.
    assert contact["phone"] == "+17402990142"
    assert contact["phone_source"] == "tel_link"
    assert contact["phone_url"] and contact["phone_url"].startswith("https://acme.test")
    assert contact["full_name"] == "Jane Smith"
    row = _business(dbconn, ids["business"])
    assert row["enriched_at"] is not None
    assert row["enrich_attempted_at"] is not None


def test_rerun_does_not_duplicate_or_recrawl(dbconn, capsys):
    _seed(dbconn, name="Acme Roofing", website="https://acme.test")
    fetch = FakeFetch({"acme.test": PAGE})
    backfill.FETCH = fetch

    assert backfill.main([]) == 0
    first_calls = len(fetch.calls)
    assert len(_contacts(dbconn)) == 1
    capsys.readouterr()

    assert backfill.main([]) == 0
    out = capsys.readouterr().out
    assert "attempted=0 found=0 not_found=0 unavailable=0 skipped=1" in out
    assert len(fetch.calls) == first_calls, "a business with an email must not be crawled again"
    assert len(_contacts(dbconn)) == 1, "re-running must not duplicate the contact"


def test_recent_success_is_not_recrawled(dbconn, capsys):
    ids = _seed(dbconn, name="Acme Roofing", website="https://acme.test")
    fetch = FakeFetch({"acme.test": PAGE})
    backfill.FETCH = fetch
    assert backfill.main([]) == 0
    first_calls = len(fetch.calls)
    # A stale/partial contact row must not be what saves this business: the
    # memory that matters is the business's own enriched_at.
    dbconn.execute("DELETE FROM contacts")
    dbconn.commit()
    capsys.readouterr()

    assert backfill.main([]) == 0
    out = capsys.readouterr().out
    assert "skipped=1" in out
    assert len(fetch.calls) == first_calls
    row = _business(dbconn, ids["business"])
    assert row["enriched_at"] is not None


def test_old_success_is_crawled_again(dbconn):
    ids = _seed(dbconn, name="Acme Roofing", website="https://acme.test")
    dbconn.execute(
        "UPDATE businesses SET enriched_at = ?, enrich_attempted_at = ? WHERE id = ?",
        ("2020-01-01T00:00:00+00:00", "2020-01-01T00:00:00+00:00", ids["business"]),
    )
    dbconn.commit()
    fetch = FakeFetch({"acme.test": PAGE})
    backfill.FETCH = fetch

    assert backfill.main([]) == 0
    assert fetch.calls, "a business enriched years ago is due another look"
    assert _contacts(dbconn)


def test_not_found_is_a_fact_not_a_failure(dbconn, capsys):
    ids = _seed(dbconn, name="Quiet Co", website="https://quiet.test")
    backfill.FETCH = FakeFetch({"quiet.test": "<html><body><h1>Quiet Co</h1></body></html>"})

    assert backfill.main([]) == 0
    out = capsys.readouterr().out
    assert "attempted=1 found=0 not_found=1 unavailable=0 skipped=0" in out
    assert _contacts(dbconn) == []
    row = _business(dbconn, ids["business"])
    assert row["enrich_attempted_at"] is not None, "an attempt is still an attempt"
    assert row["enriched_at"] is None
    assert "Quiet Co" in out


def test_broken_site_is_not_found_and_does_not_abort(dbconn, capsys):
    _seed(dbconn, name="Down Co", website="https://down.test")
    _seed(dbconn, name="Acme Roofing", website="https://acme.test")
    backfill.FETCH = FakeFetch({"acme.test": PAGE, "down.test": ""})

    assert backfill.main([]) == 0
    out = capsys.readouterr().out
    assert "attempted=2" in out
    assert "found=1" in out
    assert "Down Co" in out
    assert len(_contacts(dbconn)) == 1


def test_disabled_provider_is_unavailable_not_not_found(dbconn, capsys, monkeypatch):
    class SwitchedOff(enrich_registry.WebsiteExtractor):
        name = "hunter"
        label = "Hunter (paid)"
        keyless = False
        default_enabled = False

        def enrich(self, ctx):  # pragma: no cover - must never be called
            raise AssertionError("a switched-off provider must not run")

    monkeypatch.setattr(enrich_registry, "PROVIDERS", [SwitchedOff()])
    ids = _seed(dbconn, name="Acme Roofing", website="https://acme.test")
    backfill.FETCH = FakeFetch({"acme.test": PAGE})

    assert backfill.main([]) == 0
    out = capsys.readouterr().out
    assert "attempted=1 found=0 not_found=0 unavailable=1 skipped=0" in out
    row = _business(dbconn, ids["business"])
    assert "not_enabled" in (row["enrich_note"] or "")
    assert row["enriched_at"] is None, "nothing was found, so nothing was enriched"
    assert _contacts(dbconn) == []


def test_provider_failure_is_logged_per_business_and_the_run_continues(
    dbconn, capsys, monkeypatch
):
    class Flaky(enrich_registry.WebsiteExtractor):
        def enrich(self, ctx, *args, **kwargs):
            if "broken.test" in ctx.website:
                raise RuntimeError("kaboom on broken.test")
            return super().enrich(ctx, *args, **kwargs)

    monkeypatch.setattr(enrich_registry, "PROVIDERS", [Flaky()])
    broken = _seed(dbconn, name="Broken Co", website="https://broken.test", score=90)
    good = _seed(dbconn, name="Acme Roofing", website="https://acme.test", score=70)
    backfill.FETCH = FakeFetch({"acme.test": PAGE, "broken.test": PAGE})

    assert backfill.main([]) == 0
    out = capsys.readouterr().out
    assert "attempted=2" in out and "found=1" in out and "unavailable=1" in out
    assert "kaboom" in out, "the failure has to be visible in the run log"
    # The failure did not stop the batch: the second business was enriched.
    good_contacts = [c for c in _contacts(dbconn) if c["business_id"] == good["business"]]
    assert len(good_contacts) == 1
    assert not [c for c in _contacts(dbconn) if c["business_id"] == broken["business"]]
    assert _business(dbconn, broken["business"])["enrich_attempted_at"] is not None


def test_limit_caps_the_batch_and_default_is_small(dbconn, capsys):
    for index in range(backfill.DEFAULT_LIMIT + 3):
        _seed(dbconn, name=f"Co {index}", website=f"https://co{index}.test", score=50 + index)
    pages = {f"co{index}.test": PAGE for index in range(backfill.DEFAULT_LIMIT + 3)}
    fetch = FakeFetch(pages)
    backfill.FETCH = fetch

    assert backfill.main(["--dry-run"]) == 0
    out = capsys.readouterr().out
    assert f"attempted={backfill.DEFAULT_LIMIT} " in out
    assert "3 candidate(s) left for the next run" in out
    assert backfill.DEFAULT_LIMIT < backfill.DEFAULT_LIMIT + 3

    fetch.calls.clear()
    assert backfill.main(["--dry-run", "--limit", "2"]) == 0
    out = capsys.readouterr().out
    assert "attempted=2 " in out
    assert len(fetch.calls) <= 4, "two businesses, a handful of pages each"


def test_limit_zero_is_refused(dbconn):
    with pytest.raises(SystemExit):
        backfill.main(["--limit", "0"])


def test_campaign_flag_narrows_to_one_campaign(dbconn, capsys):
    _seed(dbconn, name="Acme Roofing", website="https://acme.test", campaign="Roofing")
    _seed(dbconn, name="Bright Dental", website="https://bright.test", campaign="Dental")
    backfill.FETCH = FakeFetch({"acme.test": PAGE, "bright.test": PAGE})

    assert backfill.main(["--dry-run", "--campaign", "Dental"]) == 0
    out = capsys.readouterr().out
    assert "attempted=1 " in out
    assert "Bright Dental" in out and "Acme Roofing" not in out

    with pytest.raises(SystemExit):
        backfill.main(["--dry-run", "--campaign", "Denta"])  # exact, never fuzzy


def test_no_website_is_skipped_not_blamed(dbconn, capsys):
    ids = _seed(dbconn, name="No Site LLC", website=None)
    fetch = FakeFetch({})
    backfill.FETCH = fetch

    assert backfill.main([]) == 0
    out = capsys.readouterr().out
    assert "attempted=0 found=0 not_found=0 unavailable=0 skipped=1" in out
    assert "no_website=1" in out
    assert fetch.calls == [], "nothing to read means nothing to fetch"
    row = _business(dbconn, ids["business"])
    assert row["enrich_attempted_at"] is None, "a business without a site was never looked at"


def test_existing_business_email_is_never_moved(dbconn, capsys):
    first = _seed(dbconn, name="Acme Roofing", website="https://acme.test", score=90)
    second = _seed(dbconn, name="Acme Roofing North", website="https://acme.test", score=80)
    dbconn.execute(
        "INSERT INTO contacts (id, business_id, email, email_status, email_source,"
        " is_primary, created_at) VALUES (?, ?, ?, 'unverified', 'manual', 1, ?)",
        (db.new_id(), first["business"], "jane@acme.test", db.utcnow()),
    )
    dbconn.commit()
    backfill.FETCH = FakeFetch({"acme.test": PAGE})

    assert backfill.main([]) == 0
    out = capsys.readouterr().out
    emails = [c["email"] for c in _contacts(dbconn) if c["email"]]
    assert emails == ["jane@acme.test"], "a unique mailbox is not reassigned by a crawler"
    assert "belongs to another business" in out
    # The second business still got the phone and owner it could legitimately have.
    second_contacts = [c for c in _contacts(dbconn) if c["business_id"] == second["business"]]
    assert second_contacts and second_contacts[0]["phone"] == "+17402990142"
