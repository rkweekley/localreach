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
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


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
        # Ownership lookups: the Leads view groups by client and the unassigned
        # bucket anti-joins on both columns, so both need an index.
        conn.commit()
    finally:
        conn.close()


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
