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
decision, not because a bad week aged out of the trailing window. That decision
is also where DNS gets checked: `activate()` refuses to enable a domain whose
SPF, DKIM or DMARC does not resolve (see the activation preflight below).
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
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


# --- activation preflight -------------------------------------------------
#
# Pausing a domain is decided by numbers. Enabling one is decided by a human,
# and that is the only cheap moment to notice that its DNS is broken: once the
# domain is in the pool, every send through it is a chance to burn the install's
# reputation on mail receivers were told to distrust.
#
# So activation asks three questions and refuses on any doubt:
#
#   SPF   is there a v=spf1 record at the domain, and does it include us?
#   DKIM  is a public key published at <selector>._domainkey.<domain>?
#   DMARC is there a policy (v=DMARC1 with p=) at _dmarc.<domain>?
#
# Two rules shape the code below. A lookup that could not be answered is not a
# pass - "we could not tell" must never enable a domain, so it reports
# `unknown` and blocks exactly like a failure. And a failure has to be
# actionable: it names the record, prints the record text that was found, and
# says what to publish, because "preflight failed" is the message that sends an
# operator to guesswork.
#
# The resolver is injectable as `resolver(name, rtype) -> (status, answers)`,
# mirroring `verify._doh`, so tests never touch the network. Nothing here
# creates records: publishing is the operator's job, and the registrar's API is
# out of scope.

# Mailgun's US signing selector; Mailgun EU domains publish under `smtp`.
DKIM_SELECTOR = "mailgun"
# Which SPF mechanism actually authorizes a provider's sending IPs. An SPF
# record that exists but omits this is a record that will fail our mail.
PROVIDER_SPF_INCLUDE = {"mailgun": "include:mailgun.org"}
_DOMAIN_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$")


def _default_resolver(name: str, rtype: str) -> tuple[int | None, list[str]]:
    """Reuse verify's DoH client so there is one DNS implementation, not two.

    Imported per call (not bound at module load) so tests and operators can
    swap `verify._doh` and have it take effect here.
    """
    from .verify import _doh

    return _doh(name, rtype)


def bare_domain(value) -> str:
    """The registrable domain in a user-supplied string, lowercased.

    Accepts what an operator actually pastes - an address, a URL, a trailing
    dot - and never invents a suffix. Validation is `_valid_domain`'s job.
    """
    text = str(value or "").strip().lower()
    if "://" in text:
        text = text.split("://", 1)[1]
    text = text.split("/", 1)[0]
    if "@" in text:
        text = text.rsplit("@", 1)[-1]
    return text.strip().strip(".")


def _valid_domain(domain: str) -> bool:
    return len(domain) <= 253 and bool(_DOMAIN_RE.match(domain))


def _clean_txt(data: str) -> str:
    """One DNS answer -> the record text.

    DoH preserves the zone file's quoting, and RFC 7208 requires a TXT record
    split across character-strings to be concatenated *without* separators. A
    DKIM key is long enough to be split, so joining with a space would corrupt
    the very key we are trying to verify.
    """
    text = str(data or "").strip()
    if '"' in text:
        chunks = re.findall(r'"([^"]*)"', text)
        if chunks:
            return "".join(chunks)
    return text


def _txt(resolver, name: str) -> tuple[bool, list[str]]:
    """(answered, records). `answered=False` means the lookup itself failed."""
    try:
        status, answers = resolver(name, "TXT")
    except Exception:  # noqa: BLE001 - a broken resolver must not read as a pass
        log.warning("TXT lookup raised for %s", name, exc_info=True)
        return False, []
    if status not in (0, 3):  # 0 = NOERROR, 3 = NXDOMAIN; anything else is unknown
        return False, []
    records = [r for r in (_clean_txt(a) for a in (answers or [])) if r]
    return True, records


def _check(record: str, name: str, status: str, detail: str, publish: str,
           raw: str = "", found: bool = False, **extra) -> dict:
    """One preflight result. `status` is pass, fail or unknown - never a bool,
    because "could not resolve" and "resolved to nothing" need different words.
    """
    check = {
        "record": record,
        "name": name,
        "type": "TXT",
        "status": status,
        "found": found,
        "raw": raw,
        "detail": detail,
        "publish": publish,
    }
    check.update(extra)
    return check


def _spf_target(records: list[str], include: str) -> str:
    """The SPF record this domain should end up with, given what it has now."""
    existing = next((r for r in records if r.lower().startswith("v=spf1")), "")
    if not existing:
        return f"v=spf1 {include} ~all".replace("  ", " ") if include else "v=spf1 ~all"
    if not include or include.lower() in existing.lower():
        return existing
    parts = existing.split()
    tail = next((p for p in reversed(parts[1:]) if p.lower().endswith("all")), "~all")
    head = [p for p in parts[1:] if p != tail]
    return " ".join(["v=spf1", *head, include, tail])


def _spf_check(domain: str, provider: str, resolver) -> dict:
    include = PROVIDER_SPF_INCLUDE.get(provider, "")
    answered, records = _txt(resolver, domain)
    publish = f'TXT {domain} = "{_spf_target(records, include)}"'
    spf = [r for r in records if r.lower().startswith("v=spf1")]

    if not answered:
        return _check(
            "spf", domain, "unknown",
            f"could not resolve TXT at {domain}: the DNS lookup itself failed, so SPF is"
            " unconfirmed. Fix resolver access and re-run the preflight.",
            publish,
        )
    if not spf:
        other = f" ({len(records)} other TXT record(s) there, none starting with v=spf1)" if records else ""
        return _check(
            "spf", domain, "fail",
            f"missing SPF TXT record at {domain}{other}: nothing authorizes any server to"
            " send mail as this domain.",
            publish,
        )
    if len(spf) > 1:
        return _check(
            "spf", domain, "fail",
            f"multiple SPF records at {domain}: {len(spf)} TXT records start with v=spf1"
            " (" + " | ".join(spf) + "). Receivers treat that as a permanent error"
            " (RFC 7208); merge them into one record.",
            publish, raw=" | ".join(spf), found=True,
        )
    if include and include.lower() not in spf[0].lower():
        return _check(
            "spf", domain, "fail",
            f"SPF record at {domain} does not authorize {provider}: {spf[0]!r} has no"
            f" {include}, so mail sent through {provider} fails SPF.",
            publish, raw=spf[0], found=True,
        )
    return _check(
        "spf", domain, "pass",
        f"SPF published at {domain} authorizes {include or provider}.",
        "", raw=spf[0], found=True,
    )


def _dkim_check(domain: str, selector: str, resolver) -> dict:
    name = f"{selector}._domainkey.{domain}"
    publish = (
        f'TXT {name} = "v=DKIM1; k=rsa; p=<public key from the provider>"'
    )
    answered, records = _txt(resolver, name)
    if not answered:
        return _check(
            "dkim", name, "unknown",
            f"could not resolve TXT at {name}: the DNS lookup itself failed, so the DKIM"
            " key is unconfirmed. Fix resolver access and re-run the preflight.",
            publish,
        )
    keys = [r for r in records if "p=" in r.lower() or r.lower().startswith("v=dkim1")]
    if not keys:
        seen = f" Its TXT record(s) do not look like a DKIM key: {' | '.join(records)}" if records else ""
        return _check(
            "dkim", name, "fail",
            f"missing DKIM TXT record for selector '{selector}' at {name}: signatures"
            f" this domain emits cannot be verified.{seen}",
            publish
            + f". Copy the DKIM public key the provider shows for {domain}"
            " (Mailgun -> Sending -> Domains -> DNS records); it is the public half of"
            " the key pair the provider holds, so it cannot be generated here.",
            raw=" | ".join(records), found=bool(records),
        )
    key = keys[0]
    if re.search(r"(?:^|;)\s*p\s*=\s*(?:;|$)", key):
        return _check(
            "dkim", name, "fail",
            f"DKIM key at {name} is revoked: the record's p= tag is empty, which tells"
            " receivers to ignore signatures made with this selector.",
            publish + f". Publish the current key from the provider for {domain}.",
            raw=key, found=True,
        )
    return _check(
        "dkim", name, "pass",
        f"DKIM key published at {name} (selector '{selector}').",
        "", raw=key, found=True,
    )


def _dmarc_check(domain: str, resolver) -> dict:
    name = f"_dmarc.{domain}"
    publish = f'TXT {name} = "v=DMARC1; p=none; rua=mailto:dmarc@{domain}"'
    answered, records = _txt(resolver, name)
    if not answered:
        return _check(
            "dmarc", name, "unknown",
            f"could not resolve TXT at {name}: the DNS lookup itself failed, so the"
            " DMARC policy is unconfirmed. Fix resolver access and re-run the preflight.",
            publish,
        )
    policies = [r for r in records if r.lower().startswith("v=dmarc1")]
    if not policies:
        seen = f" Its TXT record(s) do not start with v=DMARC1: {' | '.join(records)}" if records else ""
        return _check(
            "dmarc", name, "fail",
            f"missing DMARC TXT record at {name}: no policy is published, so receivers"
            f" have nothing telling them how to treat unauthenticated mail.{seen}",
            publish, raw=" | ".join(records), found=bool(records),
        )
    if len(policies) > 1:
        return _check(
            "dmarc", name, "fail",
            f"multiple DMARC records at {name}: {len(policies)} records start with"
            " v=DMARC1. Receivers treat more than one as no policy at all (RFC 7489);"
            " keep one.",
            publish, raw=" | ".join(policies), found=True,
        )
    policy = re.search(r"(?:^|;)\s*p\s*=\s*(none|quarantine|reject)\b", policies[0], re.I)
    if not policy:
        return _check(
            "dmarc", name, "fail",
            f"DMARC record at {name} has no usable policy: {policies[0]!r} is missing a"
            " p= tag (none, quarantine or reject), so it enforces nothing.",
            publish, raw=policies[0], found=True,
        )
    return _check(
        "dmarc", name, "pass",
        f"DMARC policy published at {name}: p={policy.group(1).lower()}.",
        "", raw=policies[0], found=True, policy=policy.group(1).lower(),
    )


def preflight(domain: str, selector: str | None = None, provider: str = "mailgun",
              resolver=None) -> dict:
    """Check everything activation needs, without touching the database.

    Returns per-record results with the raw record text, an overall `ok`, and a
    one-line summary. `ok` is True only when all three records pass: unknown
    lookups fail it too.
    """
    domain = bare_domain(domain)
    if not _valid_domain(domain):
        raise ValueError(f"not a domain: {domain!r}")
    provider = (provider or "mailgun").strip().lower()
    selector = (str(selector or "").strip().lower() or DKIM_SELECTOR)
    resolve = resolver or _default_resolver

    checks = [
        _spf_check(domain, provider, resolve),
        _dkim_check(domain, selector, resolve),
        _dmarc_check(domain, resolve),
    ]
    failed = [c for c in checks if c["status"] != "pass"]
    ok = not failed
    if ok:
        summary = "SPF, DKIM and DMARC all pass"
    else:
        summary = f"{len(failed)} of {len(checks)} checks not passing: " + ", ".join(
            f"{c['record']} ({c['status']})" for c in failed
        )
    return {
        "domain": domain,
        "provider": provider,
        "dkim_selector": selector,
        "ok": ok,
        "checked_at": utcnow(),
        "summary": summary,
        "failures": [c["record"] for c in failed],
        "checks": checks,
    }


def activate(conn, domain: str, *, actor: str = "", force: bool = False,
             selector: str | None = None, provider: str | None = None,
             resolver=None) -> dict:
    """Enable a sending domain, but only on a passing preflight.

    `force` exists because a real install can hit a provider-side outage at the
    moment an operator needs to send, and a check that can never be overridden
    is a check people route around. The override is never anonymous: it needs
    `actor`, and the forced state, every failing detail and that actor are
    written to `events` so the exception stays visible in the audit trail.

    Returns `{"activated": False, ...}` for a refused activation - no row is
    written - and `{"activated": True, ...}` otherwise. The caller commits.
    """
    domain = bare_domain(domain)
    if not _valid_domain(domain):
        raise ValueError(f"not a domain: {domain!r}")
    actor = str(actor or "").strip()

    row = conn.execute(
        "SELECT * FROM sending_domains WHERE lower(domain) = ?", (domain,)
    ).fetchone()
    provider = (provider or (row["provider"] if row else "") or "mailgun").strip().lower()
    report = preflight(domain, selector=selector, provider=provider, resolver=resolver)

    forced = bool(force and not report["ok"])
    if not report["ok"] and not force:
        log.warning("refused to activate %s: %s", domain, report["summary"])
        return {
            "activated": False,
            "domain": domain,
            "reason": "preflight_failed",
            "detail": report["summary"],
            "preflight": report,
        }
    if forced and not actor:
        raise ValueError(
            f"forcing {domain} past a failing preflight requires actor: an override"
            " nobody signed is indistinguishable from a mistake"
        )

    at = utcnow()
    if row:
        conn.execute(
            "UPDATE sending_domains SET status = 'enabled', disabled_reason = NULL,"
            " activated_at = ?, activated_by = ? WHERE id = ?",
            (at, actor or None, row["id"]),
        )
        created = False
    else:
        conn.execute(
            "INSERT INTO sending_domains"
            " (id, domain, provider, status, weight, daily_cap, activated_at,"
            "  activated_by, created_at)"
            " VALUES (?, ?, ?, 'enabled', 1, NULL, ?, ?, ?)",
            (new_id(), domain, provider, at, actor or None, at),
        )
        created = True

    conn.execute(
        "INSERT INTO events (id, event_key, message_id, type, payload, created_at)"
        " VALUES (?, NULL, NULL, 'domain_activated', ?, ?)",
        (
            new_id(),
            json.dumps(
                {
                    "domain": domain,
                    "actor": actor,
                    "forced": forced,
                    "created": created,
                    "dkim_selector": report["dkim_selector"],
                    "summary": report["summary"],
                    "checks": [
                        {
                            "record": c["record"],
                            "name": c["name"],
                            "status": c["status"],
                            "detail": c["detail"],
                        }
                        for c in report["checks"]
                    ],
                },
                default=str,
            )[:4000],
            at,
        ),
    )
    level = logging.WARNING if forced else logging.INFO
    log.log(level, "sending domain activated: %s (actor=%s, forced=%s)",
            domain, actor or "-", forced)
    return {
        "activated": True,
        "domain": domain,
        "created": created,
        "forced": forced,
        "actor": actor,
        "activated_at": at,
        "preflight": report,
    }
