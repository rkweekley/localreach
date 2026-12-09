"""Contact provenance and the enrichment ledger (LR-01).

A contact has to answer one question without a human remembering the answer: how
did this address get into the system? "Found on their contact page", "guessed
from a first.last pattern" and "imported from a CSV a client mailed us" are
different claims with very different risk, and a blank column cannot tell them
apart. The product rule for signals is evidence-or-nothing; this pins the same
bar for contact data.

Three things are tested here:

* the storage layer defaults an unexplained address to ``source='unknown'`` and
  ``verify_status='unverified'``, so an insert path that forgets provenance
  records ignorance instead of inventing a provider;
* the migration is additive and idempotent - a database that already holds
  contacts upgrades without losing a row, and a second boot changes nothing;
* ``record_contact_provenance()`` writes what it was told and refuses to write a
  contradiction (evidence attached to an 'unknown' source, a confidence outside
  0-100, a status nobody defined, a contact that does not exist).
"""

import sqlite3
from typing import Any, cast

import pytest

from app import db
from app.db import connect, init_db, new_id, record_contact_provenance, utcnow

PROVENANCE_COLUMNS = ("source", "source_url", "confidence", "verified_at", "verify_status")

# The pre-LR-01 shape of the two tables the migration touches. Kept verbatim so
# the upgrade test exercises a database that really existed, not a convenient
# approximation of one.
LEGACY_SCHEMA = """
CREATE TABLE businesses (
  id            TEXT PRIMARY KEY,
  name          TEXT NOT NULL,
  category      TEXT,
  category_group TEXT,
  address1      TEXT,
  city          TEXT,
  state         TEXT,
  postal_code   TEXT,
  country       TEXT DEFAULT 'US',
  latitude      REAL,
  longitude     REAL,
  phone         TEXT,
  website       TEXT,
  domain        TEXT,
  rating        REAL,
  review_count  INTEGER DEFAULT 0,
  years_in_business INTEGER,
  is_franchise  INTEGER DEFAULT 0,
  employee_estimate INTEGER,
  source        TEXT NOT NULL,
  source_ref    TEXT,
  fetched_at    TEXT,
  license_note  TEXT,
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_biz_geo ON businesses (state, city, category);
CREATE INDEX IF NOT EXISTS idx_biz_domain ON businesses (domain);

CREATE TABLE contacts (
  id            TEXT PRIMARY KEY,
  business_id   TEXT NOT NULL REFERENCES businesses(id),
  full_name     TEXT,
  title         TEXT,
  email         TEXT,
  email_status  TEXT DEFAULT 'unverified',
  email_source  TEXT,
  verified_at   TEXT,
  linkedin      TEXT,
  is_primary    INTEGER DEFAULT 0,
  created_at    TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_contact_email ON contacts (email) WHERE email IS NOT NULL;
"""


@pytest.fixture(autouse=True)
def _schema():
    init_db()
    yield


@pytest.fixture(scope="module", autouse=True)
def _teardown():
    """Leave the shared test database as we found it.

    Every test file runs against the same sqlite file, so rows we leave behind
    break other modules' cleanup. Everything here is namespaced ``cp-``.
    """
    yield
    conn = connect()
    try:
        conn.execute("DELETE FROM contacts WHERE business_id LIKE 'cp-%'")
        conn.execute("DELETE FROM businesses WHERE id LIKE 'cp-%'")
        conn.commit()
    finally:
        conn.close()


def _business(conn, bid="cp-biz"):
    if not conn.execute("SELECT 1 FROM businesses WHERE id = ?", (bid,)).fetchone():
        conn.execute(
            "INSERT INTO businesses (id, name, source, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (bid, "Provenance Test Co", "csv", utcnow(), utcnow()),
        )
    return bid


def _contact(conn, **cols):
    """Insert a contact through the storage layer the way production does."""
    cid = new_id()
    row = {
        "id": cid,
        "business_id": _business(conn),
        "email": f"cp-{cid[:8]}@provenance-test.example",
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


def _provenance(conn, cid):
    return conn.execute(
        "SELECT source, source_url, confidence, verify_status, verified_at"
        "  FROM contacts WHERE id = ?",
        (cid,),
    ).fetchone()


def test_columns_exist_with_honest_defaults():
    conn = connect()
    try:
        info = {r["name"]: r for r in conn.execute("PRAGMA table_info(contacts)")}
    finally:
        conn.close()

    for name in PROVENANCE_COLUMNS:
        assert name in info, f"contacts.{name} is missing"

    assert info["source"]["notnull"] == 1
    assert (info["source"]["dflt_value"] or "").strip("'") == "unknown"
    assert info["verify_status"]["notnull"] == 1
    assert (info["verify_status"]["dflt_value"] or "").strip("'") == "unverified"
    assert info["confidence"]["type"].upper() == "INTEGER"
    assert info["source_url"]["type"].upper() == "TEXT"
    assert info["verified_at"]["type"].upper() == "TEXT"


def test_insert_without_provenance_records_unknown_not_an_invented_value():
    conn = connect()
    try:
        cid = _contact(conn)
        row = _provenance(conn, cid)
    finally:
        conn.close()

    assert row["source"] == "unknown"
    assert row["source_url"] is None
    assert row["confidence"] is None
    assert row["verify_status"] == "unverified"
    assert row["verified_at"] is None


def test_storage_layer_refuses_a_null_source_and_an_impossible_confidence():
    """The constraints have to live in the table, not only in the helper.

    A future insert path that skips record_contact_provenance() must still be
    unable to store NULL provenance or 140% confidence.
    """
    conn = connect()
    try:
        cid = _contact(conn)
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE contacts SET source = NULL WHERE id = ?", (cid,))
        conn.rollback()
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE contacts SET confidence = 101 WHERE id = ?", (cid,))
        conn.rollback()
    finally:
        conn.close()


def test_helper_records_where_the_address_came_from():
    conn = connect()
    try:
        cid = _contact(conn)
        out = record_contact_provenance(
            conn,
            cid,
            source="Website",
            source_url="https://provenance-test.example/contact",
            confidence=90,
            verify_status="verified",
        )
        conn.commit()
    finally:
        conn.close()

    assert out["id"] == cid
    assert out["source"] == "website"  # labels are normalised, not echoed back
    assert out["source_url"] == "https://provenance-test.example/contact"
    assert out["confidence"] == 90
    assert out["verify_status"] == "verified"
    assert out["verified_at"], "a verified contact with no timestamp is not auditable"


def test_helper_stores_unknown_when_there_is_no_evidence():
    conn = connect()
    try:
        cid = _contact(conn)
        out = record_contact_provenance(conn, cid)
        conn.commit()
        blank = record_contact_provenance(conn, cid, source="   ")
        conn.commit()
    finally:
        conn.close()

    for row in (out, blank):
        assert row["source"] == "unknown"
        assert row["source_url"] is None
        assert row["confidence"] is None
        assert row["verify_status"] == "unverified"


def test_unknown_source_cannot_carry_evidence():
    conn = connect()
    try:
        cid = _contact(conn)
        with pytest.raises(ValueError):
            record_contact_provenance(
                conn, cid, source="unknown", source_url="https://provenance-test.example/x"
            )
        with pytest.raises(ValueError):
            record_contact_provenance(conn, cid, source="", confidence=80)
        # Nor can a URL be bolted onto a row that still has no source at all.
        with pytest.raises(ValueError):
            record_contact_provenance(
                conn, cid, source_url="https://provenance-test.example/x"
            )
        conn.rollback()
        assert _provenance(conn, cid)["source"] == "unknown"
    finally:
        conn.close()


def test_confidence_must_be_an_int_between_0_and_100():
    conn = connect()
    try:
        cid = _contact(conn)
        for good in (0, 100):
            assert (
                record_contact_provenance(
                    conn, cid, source="import", confidence=good
                )["confidence"]
                == good
            )
        conn.commit()
        for bad in (-1, 101, "80", 12.5, True):
            with pytest.raises(ValueError):
                # Deliberately wrong types: a caller bug must not reach the ledger.
                record_contact_provenance(
                    conn, cid, source="import", confidence=cast(Any, bad)
                )
        conn.rollback()
        assert _provenance(conn, cid)["confidence"] == 100
    finally:
        conn.close()


def test_verify_status_must_be_one_we_defined():
    conn = connect()
    try:
        cid = _contact(conn)
        with pytest.raises(ValueError):
            record_contact_provenance(conn, cid, verify_status="probably fine")
        assert record_contact_provenance(conn, cid, verify_status="VERIFIED")[
            "verify_status"
        ] == "verified"
        conn.commit()
    finally:
        conn.close()


def test_a_later_verdict_does_not_erase_the_evidence_behind_the_address():
    """Patch semantics: a verification pass stamps the verdict and keeps the URL."""
    conn = connect()
    try:
        cid = _contact(conn)
        url = "https://provenance-test.example/team"
        record_contact_provenance(
            conn, cid, source="website", source_url=url, confidence=70
        )
        conn.commit()
        out = record_contact_provenance(conn, cid, verify_status="invalid")
        conn.commit()
    finally:
        conn.close()

    assert out["source"] == "website"
    assert out["source_url"] == url
    assert out["confidence"] == 70
    assert out["verify_status"] == "invalid"
    assert out["verified_at"]


def test_helper_refuses_a_contact_that_does_not_exist():
    conn = connect()
    try:
        with pytest.raises(KeyError):
            record_contact_provenance(conn, "cp-no-such-contact", source="manual")
    finally:
        conn.close()


def test_migration_upgrades_a_legacy_database_without_losing_a_row(tmp_path, monkeypatch):
    """The upgrade path: a real pre-LR-01 database, with contacts in it."""
    db_file = tmp_path / "legacy.db"
    legacy = sqlite3.connect(db_file)
    legacy.executescript(LEGACY_SCHEMA)
    legacy.execute(
        "INSERT INTO businesses (id, name, source, created_at, updated_at)"
        " VALUES ('legacy-biz', 'Legacy Co', 'osm', '2026-01-01T00:00:00Z',"
        " '2026-01-01T00:00:00Z')"
    )
    legacy.execute(
        "INSERT INTO contacts (id, business_id, full_name, email, email_status,"
        " email_source, verified_at, is_primary, created_at)"
        " VALUES ('legacy-c1', 'legacy-biz', 'Ada Owner', 'ada@legacy.example',"
        " 'verified', 'website', '2026-02-02T00:00:00Z', 1, '2026-01-01T00:00:00Z')"
    )
    legacy.execute(
        "INSERT INTO contacts (id, business_id, email, created_at)"
        " VALUES ('legacy-c2', 'legacy-biz', NULL, '2026-01-03T00:00:00Z')"
    )
    legacy.commit()
    legacy.close()

    monkeypatch.setenv("LOCALREACH_DB", str(db_file))
    init_db()
    # Booting a second time must be a no-op, not a duplicate-column crash.
    init_db()

    conn = connect()
    try:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(contacts)")}
        rows = {
            r["id"]: r
            for r in conn.execute(
                "SELECT id, email, email_status, verified_at, source, source_url,"
                " confidence, verify_status FROM contacts ORDER BY id"
            )
        }
        # Nothing left for the migrator to do once the columns are there.
        assert db._ensure_columns(conn) == []
    finally:
        conn.close()

    assert set(PROVENANCE_COLUMNS) <= cols
    assert len(rows) == 2, "the migration dropped rows"

    first = rows["legacy-c1"]
    assert first["email"] == "ada@legacy.example"
    assert first["email_status"] == "verified"
    assert first["verified_at"] == "2026-02-02T00:00:00Z", "an existing stamp was lost"
    # email_source predates this ledger and had looser semantics; legacy rows
    # start out honestly unaccounted for rather than inheriting a label that
    # never meant what `source` means now.
    assert first["source"] == "unknown"
    assert first["verify_status"] == "unverified"
    assert first["source_url"] is None and first["confidence"] is None

    second = rows["legacy-c2"]
    assert second["email"] is None
    assert second["source"] == "unknown"
    assert second["verify_status"] == "unverified"
