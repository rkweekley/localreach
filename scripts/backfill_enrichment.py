#!/usr/bin/env python3
"""Backfill contact data onto prospects that were discovered before LR-02/LR-03.

Most campaigns were discovered before the email finder and the phone/owner
extractor existed. The businesses are already in `campaign_prospects` and the
scoring is done, but their `contacts` rows carry no way to reach anybody, so the
operator sees a qualified prospect they cannot mail. Re-running discovery to fix
that would re-query every provider and re-score what is already scored - slow,
rate-limited work to answer a question one page can answer.

This is the bounded middle path: walk the prospects that still have no contact
email, look at the business's own website once, store what the page actually
says, and remember having looked so the next run starts where this one stopped.

The rules it keeps are the rules the rest of enrichment keeps:

  * evidence or nothing - every stored value carries the page that printed it;
  * a business reached inside the last 30 days is not crawled again;
  * "not found" is a fact about the business, not a failure of the run, and a
    failure on one business never aborts the batch;
  * a provider that is switched off is *unavailable* - it is never reported as
    a provider that looked and found nothing.

Usage:
    python scripts/backfill_enrichment.py                  # 10 businesses
    python scripts/backfill_enrichment.py --dry-run        # count, write nothing
    python scripts/backfill_enrichment.py --limit 25
    python scripts/backfill_enrichment.py --campaign "Roofing - Columbus"

Nothing here sends mail or schedules anything: wiring a schedule is deliberately
left to whoever owns the cron, and DRY_RUN stays the app's business.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app.db as db  # noqa: E402
from app import audit, enrich  # noqa: E402
from app.db import connect, new_id, utcnow  # noqa: E402
from app.sources import enrich_registry  # noqa: E402
from app.sources.base import EnrichContext  # noqa: E402

# A batch, not a sweep. The default run is small enough that somebody can read
# every line it prints, and the next run continues from the oldest attempt.
DEFAULT_LIMIT = 10

# A business we already reached inside this window is left alone. Re-crawling a
# site that answered a week ago buys nothing and costs somebody a request.
RECENT_DAYS = 30

# Confidence for an address read off the business's own page, on the same scale
# as app.enrich._CONFIDENCE (tel_link 90 / website_text 80 / owner_statement 70).
EMAIL_CONFIDENCE = 80

# Injected by the test suite so the backfill never touches the network there.
# Nothing else in the app sets this; production runs use app.audit.fetch.
FETCH: Callable[[str], object] | None = None


def _when(raw: object) -> datetime | None:
    """Parse a stored ISO-8601 timestamp; None when empty or unreadable."""
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _recently_enriched(row: dict, cutoff: datetime) -> bool:
    stamp = _when(row.get("enriched_at"))
    return stamp is not None and stamp >= cutoff


def _site(row: dict) -> str:
    """The page to read: the site on file, else the domain we already stored.

    Same fallback the find-email route uses. A domain with no website is still
    a business address, not a guess about one.
    """
    return (row.get("website") or "").strip() or (row.get("domain") or "").strip()


def _url(value: object) -> str | None:
    text = str(value or "").strip()
    return text if text.startswith(("http://", "https://")) else None


def _campaign_id(conn, value: str | None) -> tuple[str | None, str]:
    """Resolve --campaign by exact id or exact name; never fuzzy."""
    text = (value or "").strip()
    if not text:
        return None, ""
    row = conn.execute("SELECT id, name FROM campaigns WHERE id = ?", (text,)).fetchone()
    if row is not None:
        return dict(row)["id"], dict(row)["name"]
    hits = [
        dict(hit)
        for hit in conn.execute(
            "SELECT id, name FROM campaigns WHERE name = ? COLLATE NOCASE", (text,)
        )
    ]
    if len(hits) == 1:
        return hits[0]["id"], hits[0]["name"]
    if not hits:
        raise SystemExit(f"no campaign matches {text!r} (exact id or exact name only)")
    raise SystemExit(f"{text!r} matches {len(hits)} campaigns; pass the campaign id")


def _candidates(conn, campaign_id: str | None) -> tuple[list[dict], set[str]]:
    """Prospects in scope, plus the set of businesses that already have an email.

    Ordered so a run always starts with the businesses nobody has looked at:
    attempted-but-empty businesses come last, so a site that is down today does
    not starve the rest of the queue.
    """
    sql = [
        "SELECT b.id AS business_id, b.name, b.website, b.domain,",
        "       b.enrich_attempted_at, b.enriched_at,",
        "       MAX(p.score) AS score",
        "  FROM campaign_prospects p",
        "  JOIN businesses b ON b.id = p.business_id",
        " WHERE p.status <> 'rejected'",
    ]
    params: list[str] = []
    if campaign_id:
        sql.append("   AND p.campaign_id = ?")
        params.append(campaign_id)
    sql.append(" GROUP BY b.id")
    sql.append(
        " ORDER BY (b.enrich_attempted_at IS NOT NULL), b.enrich_attempted_at,"
        " MAX(p.score) DESC, b.name"
    )
    rows = [dict(row) for row in conn.execute("\n".join(sql), params)]
    reached = {
        dict(row)["business_id"]
        for row in conn.execute(
            "SELECT business_id FROM contacts WHERE COALESCE(TRIM(email), '') <> ''"
        )
    }
    return rows, reached


def _best_email(emails: Iterable[dict]) -> dict | None:
    """The first address that is not a role mailbox, else the first one at all.

    One contact per business: a page listing sales@, jobs@ and info@ is still
    one prospect, and turning it into three contacts would triple it in the
    send pool. A role address is kept when it is the only address the business
    prints - that is the address they chose to publish.
    """
    items = [item for item in (emails or []) if (item.get("email") or "").strip()]
    for item in items:
        if not item.get("role_address"):
            return item
    return items[0] if items else None


def _stamp(
    conn,
    business_id: str,
    *,
    attempted: bool = False,
    enriched: bool = False,
    note: str = "",
) -> None:
    """Remember that we looked, and whether it worked. The caller commits."""
    now = utcnow()
    note = (note or "")[:240]
    if enriched:
        conn.execute(
            "UPDATE businesses SET enrich_attempted_at = ?, enriched_at = ?,"
            " enrich_note = ?, updated_at = ? WHERE id = ?",
            (now, now, note, now, business_id),
        )
    elif attempted:
        conn.execute(
            "UPDATE businesses SET enrich_attempted_at = ?, enrich_note = ?,"
            " updated_at = ? WHERE id = ?",
            (now, note, now, business_id),
        )


def _store(
    conn,
    row: dict,
    email: dict | None,
    phone: dict | None,
    owner: dict,
    found,
) -> str:
    """Write what was extracted. Returns a short note of what actually landed.

    Provenance goes in before the value it justifies (`record_contact_provenance`
    validates the evidence and raises on a contradiction, so a half-written
    contact cannot survive). Addresses already on another business are left
    alone: `contacts.email` is unique, and moving a mailbox between businesses
    is a human decision, not a crawler's.
    """
    bid = row["business_id"]
    parts: list[str] = []
    contact_id: str | None = None
    others = max(len(found.emails or []) - 1, 0)

    if email is not None:
        address = email["email"]
        existing = conn.execute(
            "SELECT id, business_id FROM contacts WHERE email = ?", (address,)
        ).fetchone()
        if existing is not None:
            held = dict(existing)
            if held["business_id"] == bid:
                contact_id = held["id"]
                parts.append(f"{address} already on file")
            else:
                parts.append(f"{address} belongs to another business; left alone")
        else:
            contact_id = new_id()
            first = not conn.execute(
                "SELECT 1 FROM contacts WHERE business_id = ? LIMIT 1", (bid,)
            ).fetchone()
            conn.execute(
                "INSERT INTO contacts (id, business_id, email, email_status,"
                " email_source, is_primary, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    contact_id,
                    bid,
                    address,
                    "unverified",
                    "website",
                    1 if first else 0,
                    utcnow(),
                ),
            )
            label = f"email {address}"
            if email.get("role_address"):
                label += " (role address)"
            if others:
                label += f" (+{others} more on the page)"
            parts.append(label)

    if (phone is not None or owner) and contact_id is None:
        # Phone and owner belong on a contact; reuse the emptiest existing row
        # rather than inventing a second contact for the same business.
        existing = conn.execute(
            "SELECT id FROM contacts WHERE business_id = ? AND COALESCE(phone, '') = ''"
            " ORDER BY created_at LIMIT 1",
            (bid,),
        ).fetchone()
        if existing is None:
            existing = conn.execute(
                "SELECT id FROM contacts WHERE business_id = ? ORDER BY created_at LIMIT 1",
                (bid,),
            ).fetchone()
        if existing is not None:
            contact_id = dict(existing)["id"]
        else:
            contact_id = new_id()
            conn.execute(
                "INSERT INTO contacts (id, business_id, created_at) VALUES (?, ?, ?)",
                (contact_id, bid, utcnow()),
            )

    if contact_id is not None and (phone is not None or owner):
        stored = enrich.store_contact_phone(
            conn,
            contact_id,
            {
                "phones": list(found.phones or []),
                "owner": owner,
                "site_url": _url(found.site_url) or "",
            },
        )
        contact = stored.get("contact") or {}
        if contact.get("phone"):
            parts.append(f"phone {contact['phone']} ({contact.get('phone_source')})")
        if contact.get("full_name"):
            parts.append(f"owner {contact['full_name']}")

    if contact_id is not None and email is not None:
        # The generic provenance slot is written last, and the email owns it:
        # phone evidence already lives in phone_source/phone_url, while the
        # email has no column of its own for the page that printed it. Writing
        # the email's evidence last keeps source_url pointing at the page the
        # address actually came from instead of the phone's.
        db.record_contact_provenance(
            conn,
            contact_id,
            source="website",
            source_url=_url(email.get("source_url")) or _url(found.site_url),
            confidence=EMAIL_CONFIDENCE,
        )

    _stamp(conn, bid, attempted=True, enriched=True, note=", ".join(parts))
    return ", ".join(parts) or "nothing stored"


def _enrich_one(
    conn, row: dict, *, fetch: Callable[[str], object], dry_run: bool
) -> tuple[str, str]:
    """Enrich one business. Returns (status, note) where status is one of
    found / not_found / unavailable. Never raises for a business-side problem."""
    site = _site(row)
    ctx = EnrichContext(website=site, kinds=("email", "phone"), fetch=fetch)
    found, report = enrich_registry.run(ctx)

    looked = [
        entry for entry in report.get("providers") or [] if entry.get("status") == "available"
    ]
    if not looked:
        # Nothing looked at the page. Reporting this as "not found" would blame
        # the business for a provider we switched off ourselves.
        reasons = [
            f"{entry.get('name')}: {entry.get('reason') or 'unavailable'}"
            for entry in list(report.get("providers") or []) + list(report.get("skipped") or [])
        ]
        note = "no provider ran (" + ("; ".join(reasons) or "registry empty") + ")"
        if not dry_run:
            _stamp(conn, row["business_id"], attempted=True, note=note)
            conn.commit()
        return "unavailable", note

    email = _best_email(found.emails)
    phone = (found.phones or [None])[0]
    owner = found.owner if (found.owner or {}).get("reason") == "found" else {}

    if email is None and phone is None and not owner:
        detail = found.detail or "no email address, phone number or owner name on the page"
        if not dry_run:
            _stamp(conn, row["business_id"], attempted=True, note=detail)
            conn.commit()
        return "not_found", detail

    if dry_run:
        wanted = []
        if email is not None:
            wanted.append(f"email {email['email']}")
        if phone is not None:
            wanted.append(f"phone {phone['phone']}")
        if owner:
            wanted.append(f"owner {owner.get('name')}")
        return "found", "would store " + ", ".join(wanted)

    note = _store(conn, row, email, phone, owner, found)
    conn.commit()
    return "found", note


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Backfill contact data for prospects that are already discovered."
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_LIMIT,
        help=f"businesses to enrich in this run (default {DEFAULT_LIMIT})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="report what would change and write nothing",
    )
    parser.add_argument(
        "--campaign",
        default=None,
        help="limit to one campaign by exact id or exact name",
    )
    args = parser.parse_args(argv)
    if args.limit < 1:
        parser.error("--limit must be at least 1; use a bigger number to do more")

    fetch = FETCH or audit.fetch
    conn = connect()
    try:
        campaign_id, campaign_name = _campaign_id(conn, args.campaign)
        rows, reached = _candidates(conn, campaign_id)

        cutoff = datetime.now(timezone.utc) - timedelta(days=RECENT_DAYS)
        skipped = {"no_website": 0, "has_email": 0, "recent": 0}
        todo: list[dict] = []
        for row in rows:
            if row["business_id"] in reached:
                skipped["has_email"] += 1
            elif not _site(row):
                skipped["no_website"] += 1
            elif _recently_enriched(row, cutoff):
                skipped["recent"] += 1
            else:
                todo.append(row)

        batch = todo[: args.limit]
        counts = {"attempted": 0, "found": 0, "not_found": 0, "unavailable": 0}

        scope = f"campaign {campaign_name!r}" if campaign_id else "all campaigns"
        print(
            f"enrichment backfill - {scope}, {len(rows)} prospect(s),"
            f" {len(todo)} needing a look, batch of {len(batch)}"
            + (" [DRY RUN]" if args.dry_run else "")
        )

        for row in batch:
            counts["attempted"] += 1
            try:
                status, note = _enrich_one(conn, row, fetch=fetch, dry_run=args.dry_run)
            except Exception as exc:  # noqa: BLE001 - one business must not stop the batch
                conn.rollback()
                status, note = "unavailable", f"{type(exc).__name__}: {exc}"
                try:
                    if not args.dry_run:
                        _stamp(conn, row["business_id"], attempted=True, note=note)
                        conn.commit()
                except Exception:  # noqa: BLE001 - a failed note is not worth the batch
                    conn.rollback()
            counts[status] += 1
            name = (row.get("name") or row["business_id"])[:38]
            print(f"  {status:<12}{name:<38} {note}"[:200])

        left = len(todo) - len(batch)
        print()
        print(
            ("DRY RUN - nothing written. " if args.dry_run else "APPLIED. ")
            + f"attempted={counts['attempted']} found={counts['found']}"
            + f" not_found={counts['not_found']} unavailable={counts['unavailable']}"
            + f" skipped={sum(skipped.values())}"
        )
        detail = ", ".join(f"{key}={value}" for key, value in skipped.items() if value)
        if detail:
            print(f"skipped because: {detail}")
        if left:
            print(f"{left} candidate(s) left for the next run (--limit {args.limit}).")
        if not rows:
            print("nothing in scope: no campaign prospects are waiting for contact data.")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
