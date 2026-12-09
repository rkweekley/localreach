"""Per-domain deliverability: count what the provider reports, pause what fails.

A sending domain does not fail loudly. It fails as a drift: a couple more hard
bounces each day, then a receiver starts deferring you, then the campaign simply
looks slow. By the time a human notices the replies stopped, every lead mailed in
the meantime was wasted and a reputation that took weeks to build is spent.

So the counts live in `deliverability_daily` — one row per UTC day per sending
domain — and the decision to stop using a domain is made by a threshold, not by
mood. Three rules keep that decision honest:

  * Counting is idempotent. Mailgun retries delivery events. A bounce counted
    twice is a bounce rate that is not real, and it can pause a healthy domain
    over nothing but a redelivery. Each provider event is stored in `events`
    behind a UNIQUE `event_key`; only the insert that actually created the row is
    allowed to increment a counter.

  * The event's own day is counted, not the day it arrived. A retry that lands at
    00:03 for an event from 23:58 belongs to yesterday, where the send it
    describes actually happened.

  * A pause is recorded twice: the reason on the domain row, which is what pool
    selection and the operator see, and an audit row in `events` carrying the
    numbers that triggered it. "Why is this domain off?" must never require
    reading a log that has already rotated.

Nothing here re-enables a domain. A burned domain comes back by a human
decision, not because a bad week aged out of the trailing window.
"""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr

from .config import get_settings
from .db import new_id, utcnow

log = logging.getLogger("localreach.deliverability")

# Provider event name -> the counter it increments. `failed` is resolved
# separately because only a *permanent* failure is a hard bounce: a temporary
# failure is the receiver asking us to come back later, and pausing a domain over
# a 4xx would take a healthy sender offline because someone else's queue was
# briefly full.
EVENT_COUNTERS = {
    "accepted": "sent",
    "delivered": "delivered",
    "complained": "complained",
}
HARD_FAILURE_SEVERITIES = {"permanent"}
BOUNCE_COUNTERS = {"bounced", "complained"}


def _as_dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def event_date(item: dict) -> str:
    """The UTC day the event happened, not the day it reached us."""
    try:
        stamp = float(str(item.get("timestamp")))
    except (TypeError, ValueError):
        return utcnow()[:10]
    try:
        return datetime.fromtimestamp(stamp, tz=timezone.utc).strftime("%Y-%m-%d")
    except (OverflowError, OSError, ValueError):
        return utcnow()[:10]


def message_id(item: dict) -> str:
    """The Message-ID this event is about, if the provider sent one."""
    headers = _as_dict(_as_dict(item.get("message")).get("headers"))
    return str(headers.get("message-id") or item.get("message-id") or "").strip()


def event_key(item: dict) -> str:
    """A stable identity for one provider event, so a retry is recognisable.

    Mailgun's own event id when it is present. Otherwise a digest of the fields
    it repeats verbatim on a retry: type, timestamp, recipient, severity and
    Message-ID. `description` is deliberately excluded — it is prose, and a
    reworded description must not turn one bounce into two.
    """
    ident = item.get("id")
    if isinstance(ident, str) and ident.strip():
        return ident.strip()[:200]
    parts = [
        str(item.get("event") or ""),
        str(item.get("timestamp") or ""),
        str(item.get("recipient") or "").lower(),
        str(item.get("severity") or ""),
        message_id(item),
    ]
    digest = hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def _domain_of(address: str) -> str:
    address = str(address or "").strip()
    if "<" in address and ">" in address:
        address = parseaddr(address)[1] or address
    if "@" not in address:
        return ""
    return address.rsplit("@", 1)[1].strip().strip(">").strip(".").lower()


def sending_domain(conn, item: dict) -> str:
    """Which of our domains carried the message this event is about.

    The message row is the authority — it records the domain the send pool
    actually chose. Only when there is no such row (a send from before the
    message was recorded, an event for a message we never stored) do we fall back
    to the envelope sender, then the From: header, then the configured domain.
    """
    mid = message_id(item)
    if mid:
        try:
            row = conn.execute(
                "SELECT sending_domain FROM messages WHERE provider_id = ? LIMIT 1", (mid,)
            ).fetchone()
        except Exception:  # pragma: no cover - messages may not exist on a bare db
            row = None
        if row and str(row["sending_domain"] or "").strip():
            return str(row["sending_domain"]).strip().lower()

    candidates = [
        _as_dict(item.get("envelope")).get("sender"),
        _as_dict(_as_dict(item.get("message")).get("headers")).get("from"),
        get_settings().mailgun_domain,
    ]
    for candidate in candidates:
        domain = _domain_of(candidate or "")
        if domain:
            return domain
    return ""


def window_totals(conn, domain: str, *, end: str | None = None, days: int | None = None) -> dict:
    """Sum one domain's counters over the trailing window, inclusive of `end`."""
    settings = get_settings()
    days = max(int(days or settings.deliverability_window_days), 1)
    end = str(end or utcnow())[:10]
    try:
        end_at = datetime.strptime(end, "%Y-%m-%d")
    except ValueError:
        end_at = datetime.now(timezone.utc).replace(tzinfo=None)
        end = end_at.strftime("%Y-%m-%d")
    start = (end_at - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    row = conn.execute(
        "SELECT COALESCE(SUM(sent), 0) AS sent, COALESCE(SUM(delivered), 0) AS delivered,"
        " COALESCE(SUM(bounced), 0) AS bounced, COALESCE(SUM(complained), 0) AS complained"
        " FROM deliverability_daily"
        " WHERE lower(domain) = lower(?) AND date >= ? AND date <= ?",
        (domain, start, end),
    ).fetchone()
    totals: dict = {key: int(row[key] or 0) for key in ("sent", "delivered", "bounced", "complained")}
    totals.update({"start": start, "end": end, "days": days})
    return totals


def evaluate(conn, domain: str, *, end: str | None = None, days: int | None = None) -> dict | None:
    """Is this domain over a pause threshold? Returns the finding, or None.

    Two rates matter and they are measured against different denominators:
    bounces against everything we handed the provider that we know the outcome of
    (`sent` when the account subscribes to accepted events, otherwise delivered
    plus bounced), complaints against mail that actually arrived — you cannot
    complain about mail that bounced. Both tests also require a minimum volume,
    because 1 bounce out of 4 sends is 25% and proves nothing.
    """
    settings = get_settings()
    totals = window_totals(conn, domain, end=end, days=days)
    attempted = totals["sent"] or (totals["delivered"] + totals["bounced"])
    delivered = totals["delivered"] or attempted
    bounce_rate = totals["bounced"] / attempted if attempted else 0.0
    complaint_rate = totals["complained"] / delivered if delivered else 0.0
    thresholds = {
        "window_days": totals["days"],
        "bounce_pause_rate": settings.bounce_pause_rate,
        "bounce_pause_min_volume": settings.bounce_pause_min_volume,
        "complaint_pause_rate": settings.complaint_pause_rate,
        "complaint_pause_min_volume": settings.complaint_pause_min_volume,
    }

    if attempted >= settings.bounce_pause_min_volume and bounce_rate >= settings.bounce_pause_rate:
        return {
            "kind": "bounce",
            "domain": domain,
            "rate": bounce_rate,
            "reason": (
                f"paused: hard-bounce rate {bounce_rate:.1%} over the last {totals['days']} days"
                f" ({totals['bounced']} of {attempted}) reached the"
                f" {settings.bounce_pause_rate:.1%} threshold"
            ),
            "thresholds": thresholds,
            "totals": totals,
        }
    if delivered >= settings.complaint_pause_min_volume and complaint_rate >= settings.complaint_pause_rate:
        return {
            "kind": "complaint",
            "domain": domain,
            "rate": complaint_rate,
            "reason": (
                f"paused: complaint rate {complaint_rate:.2%} over the last {totals['days']} days"
                f" ({totals['complained']} of {delivered} delivered) reached the"
                f" {settings.complaint_pause_rate:.2%} threshold"
            ),
            "thresholds": thresholds,
            "totals": totals,
        }
    return None


def pause(conn, domain: str, decision: dict) -> bool:
    """Take a domain out of the pool, with the reason an operator will read.

    Returns False when there was no enabled pool row to flip — a single-domain
    install, or a domain a human already paused. The counts are still recorded;
    refusing silently would be the failure mode this module exists to prevent, so
    it warns instead.
    """
    reason = decision["reason"]
    cur = conn.execute(
        "UPDATE sending_domains SET status = 'disabled', disabled_reason = ?"
        " WHERE lower(domain) = lower(?) AND lower(status) = 'enabled'",
        (reason, domain),
    )
    if cur.rowcount == 0:
        log.warning(
            "deliverability breach with no enabled pool row to pause: %s (%s)",
            domain,
            decision["kind"],
        )
        return False

    at = utcnow()
    conn.execute(
        "INSERT INTO events (id, event_key, message_id, type, payload, created_at)"
        " VALUES (?, NULL, NULL, 'domain_disabled', ?, ?)",
        (
            new_id(),
            json.dumps(
                {
                    "domain": domain,
                    "kind": decision["kind"],
                    "reason": reason,
                    "thresholds": decision["thresholds"],
                    "totals": decision["totals"],
                },
                default=str,
            )[:4000],
            at,
        ),
    )
    log.warning("sending domain disabled: %s — %s", domain, reason)
    return True


def record(conn, item: dict) -> dict:
    """Count one provider delivery event; pause its domain if it is now failing.

    Returns a small report the caller (and the tests) can assert on:
    `{"counted", "duplicate", "domain", "type", "counter", "paused"}`.

    The caller must commit. Everything here is one transaction by design: a
    bounce that is stored but not counted, or counted but not acted on, is worse
    than no accounting at all.
    """
    if not isinstance(item, dict):
        item = {}
    etype = str(item.get("event") or "").strip().lower()
    counter = EVENT_COUNTERS.get(etype)
    if etype == "failed" and str(item.get("severity") or "").strip().lower() in HARD_FAILURE_SEVERITIES:
        counter = "bounced"
    domain = sending_domain(conn, item)
    report = {
        "counted": False,
        "duplicate": False,
        "domain": domain,
        "type": etype,
        "counter": counter,
        "paused": None,
    }

    # This insert *is* the idempotency gate: a replay finds the key already
    # present, OR IGNORE changes nothing, and rowcount says so. Storing the event
    # and counting it are therefore the same decision — they cannot disagree.
    key = event_key(item)
    cur = conn.execute(
        "INSERT OR IGNORE INTO events (id, event_key, message_id, type, payload, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (
            new_id(),
            key,
            message_id(item) or None,
            etype or "unknown",
            json.dumps(item, default=str)[:4000],
            utcnow(),
        ),
    )
    if cur.rowcount == 0:
        report["duplicate"] = True
        log.info("ignored duplicate delivery event: %s (%s)", key, etype)
        return report

    if not counter or not domain:
        return report

    at = utcnow()
    conn.execute(
        "INSERT INTO deliverability_daily"
        " (date, domain, sent, delivered, bounced, complained, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
        f" ON CONFLICT(date, domain) DO UPDATE SET"
        f" {counter} = deliverability_daily.{counter} + 1, updated_at = excluded.updated_at",
        (
            event_date(item),
            domain,
            1 if counter == "sent" else 0,
            1 if counter == "delivered" else 0,
            1 if counter == "bounced" else 0,
            1 if counter == "complained" else 0,
            at,
            at,
        ),
    )
    report["counted"] = True

    if counter in BOUNCE_COUNTERS:
        decision = evaluate(conn, domain, end=event_date(item))
        if decision and pause(conn, domain, decision):
            report["paused"] = domain
    return report
