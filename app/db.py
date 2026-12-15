"""Thin sqlite3 layer. Postgres in prod, same DDL (see db/schema.sql).

Concurrency notes that matter in production:
  * WAL lets a webhook write while the send worker holds a transaction.
  * busy_timeout means a lock is waited out instead of raising.
  * `init_db()` is idempotent AND applies additive migrations, so an existing
    volume picks up new columns on deploy without a manual step.
"""
from __future__ import annotations

import os
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

_DEFAULT_DB = str(Path(__file__).resolve().parent.parent / "localreach.db")
SCHEMA = Path(__file__).resolve().parent.parent / "db" / "schema.sql"


def db_path() -> str:
    """Resolved per call so tests and the container can set it at any time."""
    return os.getenv("LOCALREACH_DB", _DEFAULT_DB)


def utcnow() -> str:
    """Timestamp with sub-second precision.

    Truncating to whole seconds loses up to a second of truth, which makes any
    age derived from these values overstate by up to one second: a row written
    10ms ago can look a second old the moment the clock rolls over. Progress and
    claim ages feed the stalled-queue reclaim logic, so the error must not exist.
    """
    return datetime.now(timezone.utc).isoformat()


def new_id() -> str:
    return uuid.uuid4().hex


# Company identity, used for dedupe only - display names are never rewritten.
# "Acme Roofing LLC", "Acme Roofing, Inc." and "acme roofing" are one company;
# treating them as three is how the same prospect lands in a list twice.
_LEGAL_SUFFIXES = frozenset({
    "llc", "lc", "inc", "incorporated", "co", "company", "corp", "corporation",
    "ltd", "limited", "lp", "llp", "pllc", "pc", "plc", "dba",
})


def norm_company(name: str | None) -> str:
    s = re.sub(r"[^a-z0-9\s]", " ", (name or "").lower())
    return " ".join(t for t in s.split() if t not in _LEGAL_SUFFIXES)


def connect() -> sqlite3.Connection:
    # timeout=15 + WAL: without these, a webhook writing while the send worker
    # holds a transaction fails with "database is locked" under any concurrency.
    path = db_path()
    parent = os.path.dirname(path)
    if parent:  # a misconfigured LOCALREACH_DB must not fail as "unable to open database file"
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 15000")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


# Columns added after the first release. Additive and nullable, so applying
# them to a live database is safe and needs no downtime.
_MIGRATIONS: list[tuple[str, str, str]] = [
    ("enrollments", "claimed_at", "TEXT"),
    ("enrollments", "claimed_by", "TEXT"),
    ("workspaces", "timezone", "TEXT"),
    # site research is cached on the business row: one fetch serves every email,
    # and a site that later goes offline cannot break an in-flight sequence.
    ("businesses", "site_research", "TEXT"),
    ("businesses", "researched_at", "TEXT"),
    # What the DNS check actually saw (mx hosts, spf/dmarc). Kept so a human can
    # audit any "verified" claim after the fact instead of trusting a badge.
    ("contacts", "verify_detail", "TEXT"),
    # Deterministic site-gap audit of a prospect (see app/audit.py): score plus the
    # exact findings, so "we found a problem with their site" is checkable, not vibes.
    ("research_leads", "audit_score", "INTEGER"),
    ("research_leads", "audit_detail", "TEXT"),
    # A/B: how much of the split a step gets (NULL = 1, an even share), and
    # which variant a send used, kept on the message for post-hoc analysis.
    ("sequence_steps", "variant_weight", "INTEGER"),
    # A retired A/B arm keeps its row and its message history; only the draw
    # stops choosing it. Deleting the loser would erase the evidence that it lost.
    ("sequence_steps", "is_active", "INTEGER"),
    ("messages", "variant_step_id", "TEXT"),
    # The agent writes a first-touch email for each specific lead, grounded in the
    # signal it found. Kept on the lead row so a human can read it before anything
    # is sent, and so the override survives re-enrollment.
    ("research_leads", "email_subject", "TEXT"),
    ("research_leads", "email_body", "TEXT"),
    # Step 1 of a sequence is generic by construction. For a researched lead we
    # swap in the email written for that company instead of the template.
    ("enrollments", "override_subject", "TEXT"),
    ("enrollments", "override_body", "TEXT"),
    # Who is speaking in this email. In lead-generation mode the researched
    # business is the client and the leads are its prospects, so the message is
    # written and signed as the client. NULL means the workspace speaks for
    # itself (the app's own prospecting), which is the pre-client behaviour.
    ("enrollments", "client_business_id", "TEXT"),
    ("sequences", "client_business_id", "TEXT"),
    ("sequences", "reply_to", "TEXT"),
    # Sending address for this sequence. Only useful once the client's own
    # domain is verified in Mailgun; until then the workspace's verified
    # sender carries the mail with the client's name on it.
    ("sequences", "from_email", "TEXT"),
    # Visible progress on a queued research run. A run takes minutes and the
    # worker is a separate process, so without these three columns the UI can
    # only say "waiting" - which is exactly what a dead worker looks like.
    ("research_queue", "progress_stage", "TEXT"),
    ("research_queue", "progress_note", "TEXT"),
    ("research_queue", "progress_at", "TEXT"),
    # Why a lead's domain was kept, dropped or rewritten. Without it a cleared
    # domain looks like a bug, and the next person re-adds the guess the guard
    # just removed.
    ("research_leads", "evidence_note", "TEXT"),
    # The crawler needs a memory of having tried. A lead whose site publishes no
    # address still has a domain, so "no contact yet" is permanently true and the
    # worker re-crawls the same site every tick forever - both wasteful and, from
    # the website owner's side, indistinguishable from abuse.
    ("research_leads", "discover_attempted_at", "TEXT"),
    ("research_leads", "discover_note", "TEXT"),
    # What still read as machine-written in the stored draft, recorded at the
    # write point. Kept separate from evidence_note on purpose: provenance is
    # about facts and a domain, voice is about how the copy lands.
    ("research_leads", "voice_note", "TEXT"),
    # --- REACH market intelligence (2026-12) ---------------------------------
    # Pipeline fields on the lead itself. `status` already carries the stage, so
    # these are the things a stage cannot express: who owns it, what it is worth,
    # when we promised to follow up, and how to group it.
    ("client_leads", "owner", "TEXT"),
    ("client_leads", "tags", "TEXT"),
    ("client_leads", "value_cents", "INTEGER"),
    ("client_leads", "follow_up_at", "TEXT"),
    ("client_leads", "last_activity_at", "TEXT"),
    ("client_leads", "campaign_id", "TEXT"),
    # The research queue serves two jobs now: research a client's own site, and
    # enrich one discovered prospect with decision-maker + draft. The kind keeps
    # the two prompts from being confused, which is how a client profile gets
    # overwritten by a prospect's homepage.
    ("research_queue", "kind", "TEXT"),
    ("research_queue", "campaign_id", "TEXT"),
    ("research_queue", "business_id", "TEXT"),
    ("research_queue", "payload", "TEXT"),
    # Free-text note on a campaign prospect, written by a human reviewing the
    # discovery output (ProspectPatch.notes). _PROSPECT_SELECT reads it and
    # update_prospect writes it, but the column never made it into schema.sql,
    # so it is added to pre-existing databases here.
    ("campaign_prospects", "notes", "TEXT"),
    # --- contact provenance ledger (LR-01) -----------------------------------
    # A contact is only as good as the story behind it. These four columns say
    # where the row came from, the page that printed it, how sure we are, and
    # what the last check concluded. `verified_at` already exists on the table,
    # so only the new columns are migrated. `source` and `verify_status` are
    # NOT NULL with constant defaults, so legacy rows - and any insert path that
    # forgets them - land on 'unknown'/'unverified' instead of NULL.
    ("contacts", "source", "TEXT NOT NULL DEFAULT 'unknown'"),
    ("contacts", "source_url", "TEXT"),
    ("contacts", "confidence", "INTEGER CHECK (confidence IS NULL OR (confidence BETWEEN 0 AND 100))"),
    ("contacts", "verify_status", "TEXT NOT NULL DEFAULT 'unverified'"),
    # --- phone capture (LR-03) ----------------------------------------------
    # A call step is worthless without a number, and a number with no page
    # behind it is a number nobody can defend on the phone. `phone` is stored
    # E.164 so dialers, exports and dedupe agree; `phone_source` names the
    # extraction method (tel_link | website_text) and `phone_url` the page that
    # printed the digits. The default keeps every legacy row and every insert
    # path that has not looked at a website honest: nothing is claimed until an
    # extractor actually saw the number.
    ("contacts", "phone", "TEXT"),
    ("contacts", "phone_source", "TEXT NOT NULL DEFAULT 'unknown'"),
    ("contacts", "phone_url", "TEXT"),
    # --- sending pool (LR-07) ------------------------------------------------
    # Which domain actually carried each message, and the pool's own account of
    # why the others were passed over. Recorded per message rather than per
    # campaign because "one domain went bad" is only diagnosable by looking at
    # which leads went through it and which were skipped away from it.
    ("messages", "sending_domain", "TEXT"),
    ("messages", "sending_note", "TEXT"),
    # --- activation preflight (LR-10) ---------------------------------------
    # Enabling a domain is the only moment its DNS can be checked cheaply, so
    # the row keeps the sign-off: when the preflight ran (or the override was
    # given) and who gave it. Nullable, because rows that were already enabled
    # predate the check and must not be rewritten behind the operator's back.
    ("sending_domains", "activated_at", "TEXT"),
    ("sending_domains", "activated_by", "TEXT"),
    # --- inbox read state (LR-11) -------------------------------------------
    # "Unread" cannot be derived from anything already stored: a reply that has
    # been classified looks identical to one a human has already read. The
    # timestamp is set the first time the operator opens the message and is
    # never rewritten, so the badge keeps counting replies nobody has looked at.
    ("messages", "read_at", "TEXT"),
    # --- enrichment memory (LR-05) ------------------------------------------
    # The backfill exists because thousands of prospects were discovered before
    # the email and phone extractors did. To be safe to re-run it has to know
    # three things the schema could not answer before: whether we have already
    # looked (attempted), whether that look produced anything (enriched), and
    # what it saw (note) - so a site that came back empty is not crawled again
    # every night, and a site that failed is not mistaken for one with nothing.
    ("businesses", "enrich_attempted_at", "TEXT"),
    ("businesses", "enriched_at", "TEXT"),
    ("businesses", "enrich_note", "TEXT"),
    # --- deliverability guard (LR-09) ---------------------------------------
    # The identity of a provider event. Mailgun retries delivery events, and a
    # bounce counted twice is a bounce rate that is not real - it can pause a
    # healthy domain on nothing but a redelivery. The webhook inserts with
    # OR IGNORE against a UNIQUE index on this column (created in init_db, after
    # this migration), so a replay lands on the row that already exists.
    ("events", "event_key", "TEXT"),
]


def _ensure_columns(conn: sqlite3.Connection) -> list[str]:
    applied: list[str] = []
    for table, column, decl in _MIGRATIONS:
        existing = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        if not existing:
            continue  # table not created yet; schema.sql handles it
        if column not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
            applied.append(f"{table}.{column}")
    return applied


def init_db() -> None:
    conn = connect()
    try:
        conn.executescript(SCHEMA.read_text())
        applied = _ensure_columns(conn)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_enroll_due ON enrollments(status, next_send_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_provider ON messages(provider_id)")
        # Created after _ensure_columns: on an existing volume the column only
        # exists once the migration above has added it, and schema.sql runs first.
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_msg_domain ON messages(sending_domain, created_at)"
        )
        # Partial and after the migration above, for the same reason: legacy rows
        # have no key yet, and NULLs must not collide with each other.
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_events_key"
            " ON events(event_key) WHERE event_key IS NOT NULL"
        )
        # Ownership lookups: the Leads view groups by client and the unassigned
        # bucket anti-joins on both columns, so both need an index.
        conn.commit()
    finally:
        conn.close()


# --- contact provenance (LR-01) --------------------------------------------
# The product rule is evidence-or-nothing: a signal without evidence is not a
# signal, and a contact without an account of its origin is not a lead. A blank
# column cannot answer "found, guessed, or imported?", so every row records it.
UNKNOWN_SOURCE = "unknown"
VERIFY_STATUSES = frozenset({"verified", "risky", "invalid", "unverified"})
_BLANK_SOURCES = frozenset({"", "unknown", "none", "null", "n/a", "na", "?", "-"})
_SOURCE_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,39}$")


def _clean_source(source: str | None) -> str:
    """Normalise a source label; anything blank or meaningless becomes 'unknown'."""
    raw = str(source or "").strip().lower()
    if raw in _BLANK_SOURCES:
        return UNKNOWN_SOURCE
    if not _SOURCE_RE.match(raw):
        raise ValueError(
            "source must be a short slug such as 'website', 'import' or 'guessed'; "
            f"got {source!r}"
        )
    return raw


def _clean_confidence(confidence: int | None) -> int | None:
    if confidence is None:
        return None
    # bool is an int in Python; counting True as 1% confident would bury a
    # caller bug in the ledger, so refuse it.
    if isinstance(confidence, bool) or not isinstance(confidence, int):
        raise ValueError(f"confidence must be an int 0-100 or None, got {confidence!r}")
    if not 0 <= confidence <= 100:
        raise ValueError(f"confidence must be between 0 and 100, got {confidence}")
    return confidence


def _clean_source_url(source_url: str | None) -> str | None:
    value = str(source_url).strip() if source_url is not None else ""
    if not value:
        return None
    if not value.lower().startswith(("http://", "https://")):
        raise ValueError(f"source_url must be an http(s) URL, got {source_url!r}")
    return value


def _clean_verify_status(status: str | None) -> str:
    value = str(status or "").strip().lower()
    if value not in VERIFY_STATUSES:
        raise ValueError(
            f"verify_status must be one of {sorted(VERIFY_STATUSES)}, got {status!r}"
        )
    return value


def record_contact_provenance(
    conn: sqlite3.Connection,
    contact_id: str,
    *,
    source: str | None = None,
    source_url: str | None = None,
    confidence: int | None = None,
    verify_status: str | None = None,
    verified_at: str | None = None,
) -> dict:
    """Record how a contact was produced, and return the updated contact row.

    Omitted arguments patch the row rather than clearing it, so a verification
    pass can stamp `verify_status` without erasing the URL that proves where the
    address came from. Passing a blank source (or 'unknown') explicitly is a
    downgrade: the evidence that no longer applies is dropped with it.

    Nothing is invented. An address with no account of its origin is stored as
    `source='unknown'`, and a caller that tries to attach a URL or a confidence
    score to such a row gets ValueError instead of a contradiction in the
    ledger. An unknown `contact_id` raises KeyError. The caller commits - this
    layer has never owned transactions.
    """
    row = conn.execute(
        "SELECT source, source_url, confidence, verify_status, verified_at"
        "  FROM contacts WHERE id = ?",
        (contact_id,),
    ).fetchone()
    if row is None:
        raise KeyError(f"contact {contact_id!r} does not exist")
    current = dict(row)

    explicit_source = _clean_source(source) if source is not None else None
    if explicit_source == UNKNOWN_SOURCE:
        if source_url is not None or confidence is not None:
            raise ValueError(
                "source 'unknown' cannot carry a source_url or confidence: that would "
                "fabricate the evidence this ledger exists to record"
            )
        new_source, new_url, new_confidence = UNKNOWN_SOURCE, None, None
    else:
        new_source = explicit_source or current["source"] or UNKNOWN_SOURCE
        new_url = (
            _clean_source_url(source_url)
            if source_url is not None
            else current["source_url"]
        )
        new_confidence = (
            _clean_confidence(confidence)
            if confidence is not None
            else current["confidence"]
        )

    if new_source == UNKNOWN_SOURCE and (new_url or new_confidence is not None):
        raise ValueError(
            "a contact with source 'unknown' cannot carry a source_url or confidence; "
            "record the real source (for example 'website') first"
        )

    if verify_status is not None:
        new_status = _clean_verify_status(verify_status)
    else:
        new_status = current["verify_status"] or "unverified"

    if verified_at is not None:
        new_verified_at = str(verified_at).strip() or None
    elif verify_status is not None and new_status != "unverified":
        # A verdict with no timestamp is not auditable, so stamp it now. An
        # existing timestamp is never erased by an omitted argument.
        new_verified_at = utcnow()
    else:
        new_verified_at = current["verified_at"]

    conn.execute(
        "UPDATE contacts SET source = ?, source_url = ?, confidence = ?,"
        " verify_status = ?, verified_at = ? WHERE id = ?",
        (new_source, new_url, new_confidence, new_status, new_verified_at, contact_id),
    )
    updated = conn.execute("SELECT * FROM contacts WHERE id = ?", (contact_id,)).fetchone()
    return dict(updated)


def healthcheck() -> tuple[bool, str]:
    """Readable and writable. A read-only volume is the classic silent failure."""
    try:
        conn = connect()
        try:
            conn.execute("SELECT 1").fetchone()
            conn.execute("CREATE TABLE IF NOT EXISTS _hc (x INTEGER)")
            conn.execute("INSERT INTO _hc (x) VALUES (1)")
            conn.execute("DROP TABLE IF EXISTS _hc")
            conn.commit()
            return True, "ok"
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - reported, not raised
        return False, f"{type(exc).__name__}: {exc}"


def rows(cur) -> list[dict]:
    return [dict(r) for r in cur.fetchall()]
