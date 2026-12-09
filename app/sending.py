"""Per-domain sending volume: how much one domain may send today.

A brand-new domain that blasts its ceiling on day one is a burned domain. This
module owns the two numbers that decide a domain's ceiling for a day:

* the operator's configured ceiling (`sending_domains.daily_cap`), and
* the warm-up allowance for the domain's *age*, from the ramp table in
  `config.DEFAULT_SEND_RAMP` (overridable with the `SEND_RAMP` env var).

The effective cap is `min(configured, ramp allowance)`. Once a domain is older
than the ramp table it is matured, and the ramp stops constraining it — only
the configured ceiling applies. A domain with no configured cap is still
ramped; a domain the operator never registered in `sending_domains` is not
touched by this module at all, so single-domain installs behave as before.

Usage is counted from actual sends — outbound `messages` rows since UTC
midnight — never from enrollments, because enrolling a contact sends nothing.
Counting attempted sends (including ones the provider rejects, and dry-run rows)
is deliberately conservative: the counter can overstate usage but never
understate it.

Ramp values are per day, day 1 = the domain's creation day. The table is a
config knob, not a hard-coded policy: a warm-up curve depends on how the domain
was aged, so the operator must be able to tune it without a deploy.
"""
from __future__ import annotations

from datetime import datetime, timezone

from .config import DEFAULT_SEND_RAMP


def age_days(created_at: str | None, now: datetime | None = None) -> int | None:
    """Age of a domain in days, day 1 being its creation day.

    Returns None when the timestamp cannot be read: an unreadable age must not
    silently look like a matured domain.
    """
    if not created_at:
        return None
    raw = created_at.strip().replace("Z", "+00:00")
    try:
        created = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    today = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).date()
    return max((today - created.astimezone(timezone.utc).date()).days + 1, 1)


def ramp_allowance(age: int | None, ramp: tuple[int, ...] | None = None) -> int | None:
    """The ramp ceiling for a domain of this age, or None when matured."""
    table = DEFAULT_SEND_RAMP if ramp is None else ramp
    if age is None or age > len(table):
        return None
    return table[age - 1]


def effective_cap(
    configured: int | None,
    created_at: str | None,
    ramp: tuple[int, ...] | None = None,
    now: datetime | None = None,
) -> int | None:
    """Today's ceiling: min(configured cap, ramp allowance for the age)."""
    allow = ramp_allowance(age_days(created_at, now), ramp)
    if configured is None:
        return allow
    configured = int(configured)
    return configured if allow is None else min(configured, allow)


def limit_for(
    domain: str,
    ramp: tuple[int, ...] | None = None,
    now: datetime | None = None,
) -> dict | None:
    """Everything the compliance gate needs about one sending domain.

    Returns None when the domain is not registered in `sending_domains`, so
    callers fall back to the workspace cap rather than inventing a per-domain
    ceiling for a domain nobody configured. A database error is *not* swallowed:
    a cap we cannot read must stop the send, not silently disappear.
    """
    from .config import get_settings
    from .db import connect  # local: db imports config

    if ramp is None:
        ramp = get_settings().send_ramp
    conn = connect()
    try:
        row = conn.execute(
            "SELECT domain, daily_cap, status, created_at FROM sending_domains"
            " WHERE lower(domain) = ?",
            (domain.strip().lower(),),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    age = age_days(row["created_at"], now)
    allow = ramp_allowance(age, ramp)
    configured = row["daily_cap"]
    return {
        "domain": row["domain"],
        "status": row["status"],
        "configured": configured,
        "age_days": age,
        "ramp_allowance": allow,
        "effective": effective_cap(configured, row["created_at"], ramp, now),
    }


def sent_today(workspace_id: str, domain: str, now: datetime | None = None) -> int:
    """Outbound messages this workspace sent from this domain since UTC midnight."""
    from .db import connect  # local: db imports config

    day = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).date().isoformat()
    conn = connect()
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM messages"
            " WHERE workspace_id = ? AND direction = 'outbound'"
            "   AND substr(COALESCE(sent_at, created_at), 1, 10) = ?"
            "   AND lower(CASE WHEN COALESCE(sending_domain, '') <> ''"
            "                   THEN sending_domain"
            "                   ELSE substr(COALESCE(from_email, ''),"
            "                               instr(COALESCE(from_email, ''), '@') + 1)"
            "              END) = ?",
            (workspace_id, day, domain.strip().lower()),
        ).fetchone()
        return int(row["n"] if row else 0)
    finally:
        conn.close()
