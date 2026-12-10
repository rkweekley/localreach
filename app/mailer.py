"""Mailgun transport.

DRY_RUN=1 (default) writes the rendered message to the outbox instead of
sending, so the whole pipeline is testable without touching a real domain.

Three deliberate choices:
  * No `o:tracking-opens`. Open tracking injects a pixel, hurts placement, and
    the data is unreliable. Clicks are still tracked because a click is real
    intent.
  * Every message gets `List-Unsubscribe` + `List-Unsubscribe-Post`, which is
    what makes Gmail/Yahoo one-click work. Since Feb 2024 bulk senders that
    omit these get filtered heavily.
  * Transient failures (timeout, 429, 5xx) are retried; a 4xx that is the
    sender's fault (bad domain, auth) is not — retrying auth failures just
    burns reputation.
  * The sending domain is chosen per message, not per process: see
    `choose_domain`. One Mailgun domain is one reputation, so a pool lets a bad
    week on one domain be routed around instead of stopping the funnel.
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from .config import get_settings

log = logging.getLogger(__name__)

RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}

POOL_PROVIDER = "mailgun"
POOL_ENABLED = "enabled"


def _outbox() -> Path:
    return Path(get_settings().outbox_dir)


def dry_run() -> bool:
    return get_settings().dry_run


def build_unsub_headers(url: str) -> dict[str, str]:
    return {
        "List-Unsubscribe": f"<{url}>",
        # RFC 8058: tells Gmail to POST instead of sending the user to a page.
        "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
    }


def _domain_of(address: str) -> str:
    return address.rsplit("@", 1)[-1].strip().lower() if "@" in (address or "") else ""


def _local_of(address: str) -> str:
    return address.rsplit("@", 1)[0].strip() if "@" in (address or "") else (address or "")


def pool_rows() -> list[dict]:
    """Every sending_pool row, in a stable order (disabled ones included).

    Disabled rows are returned on purpose: the reason they were skipped is what
    gets written to the message row, and "why did this lead come from that
    domain" is unanswerable if the skips vanish. A read that fails — the table
    predates this deploy, the disk is busy — degrades to "no pool", never to a
    dropped send: a pool is an improvement to the sender, not a dependency of it.
    """
    from .db import connect  # local: keeps mailer importable without the schema

    try:
        conn = connect()
        try:
            return [dict(r) for r in conn.execute(
                "SELECT id, domain, provider, status, weight, daily_cap, disabled_reason "
                "FROM sending_domains ORDER BY domain"
            )]
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - a broken pool must not stop the worker
        log.warning("sending pool unreadable (%s); using MAILGUN_DOMAIN only", exc)
        return []


def _weight(row: dict) -> int:
    try:
        return max(int(row.get("weight") or 0), 0)
    except (TypeError, ValueError):
        return 0


def choose_domain(message_id: str | None = None, *, sender: str | None = None) -> dict:
    """Pick the domain that carries one message — the same one every time.

    `message_id` is the identity of the send, not of the transport attempt. The
    draw is a sha256 of it over the pool's weights, so the same id lands on the
    same domain in every process and every deploy, with no cursor to keep in
    sync. A retry after a timeout therefore returns to the domain that may have
    already accepted the message instead of booking a second copy of it against
    a different domain's reputation.

    Returns {domain, from_email, mode, domain_id, note}:
      single       no pool rows — MAILGUN_DOMAIN, exactly as before the pool
      pool         a pooled domain won the weighted draw
      pinned       the caller sent as its own domain; the pool is not ours to apply
      fallback     pool rows exist but none is usable — MAILGUN_DOMAIN + a warning
      unconfigured no usable domain at all — the caller must not claim a send
    """
    settings = get_settings()
    base_domain = (settings.mailgun_domain or "").strip().lower()
    sender = (sender if sender is not None else settings.mailgun_sender) or ""
    sender_domain = _domain_of(sender)
    mid = (message_id or "").strip() or uuid.uuid4().hex

    rows = pool_rows()
    if not rows:
        return {"domain": base_domain, "from_email": sender, "mode": "single",
                "domain_id": None, "note": ""}

    usable: list[tuple[dict, str, int]] = []
    skipped: list[str] = []
    for row in rows:
        dom = (row.get("domain") or "").strip().lower()
        if not dom:
            continue
        provider = (row.get("provider") or POOL_PROVIDER).strip().lower()
        if provider != POOL_PROVIDER:
            skipped.append(f"{dom}: provider {provider!r} is not wired to this sender")
            continue
        status = (row.get("status") or "").strip().lower()
        if status != POOL_ENABLED:
            reason = (row.get("disabled_reason") or "").strip() or "no reason recorded"
            skipped.append(f"{dom}: {status or 'unknown'} ({reason})")
            continue
        weight = _weight(row)
        if weight <= 0:
            skipped.append(f"{dom}: weight {weight} (no share of the traffic)")
            continue
        usable.append((row, dom, weight))

    if sender_domain and any(d == sender_domain for _, d, _ in usable):
        # The caller already routed this message from the pool — the campaign
        # runner does that before compliance so the daily cap is counted against
        # the domain that actually sends. Reuse the decision: re-drawing here
        # would be a second, possibly different, answer about the same message.
        row = next(r for r, d, _ in usable if d == sender_domain)
        return {"domain": sender_domain, "from_email": sender, "mode": "pool",
                "domain_id": row.get("id"), "note": f"pool: {sender_domain} (already routed)"}

    if sender_domain and sender_domain != base_domain:
        # A workspace may send as its own domain. Rerouting that mail through one
        # of ours would put the wrong name on the envelope — leave it alone and
        # say so, rather than silently rewriting the sender.
        return {"domain": base_domain, "from_email": sender, "mode": "pinned",
                "domain_id": None,
                "note": f"{sender_domain}: sender pinned to its own domain, pool not applied"}

    if not usable:
        note = "; ".join(skipped) or "no enabled domain in the pool"
        if not base_domain:
            log.warning("no sending domain available: %s (and MAILGUN_DOMAIN is empty)", note)
            return {"domain": "", "from_email": sender, "mode": "unconfigured",
                    "domain_id": None, "note": note}
        log.warning("sending pool has no enabled domain (%s); falling back to "
                    "MAILGUN_DOMAIN %s", note, base_domain)
        return {"domain": base_domain, "from_email": sender, "mode": "fallback",
                "domain_id": None, "note": note}

    total = sum(w for _, _, w in usable)
    slot = int(hashlib.sha256(f"lr-pool:{mid}".encode()).hexdigest()[:16], 16) % total
    row, dom, weight = usable[-1]
    for candidate in usable:
        if slot < candidate[2]:
            row, dom, weight = candidate
            break
        slot -= candidate[2]

    from_email = sender
    if sender and sender_domain != dom:
        # Keep the mailbox, move the domain: info@a.com -> info@b.com. The local
        # part is what replies are addressed to, so it must not change.
        from_email = f"{_local_of(sender)}@{dom}"

    note = f"pool: {dom} (weight {weight} of {total})"
    if skipped:
        note += "; skipped " + "; ".join(skipped)
    return {"domain": dom, "from_email": from_email, "mode": "pool",
            "domain_id": row.get("id"), "note": note}


def send(from_email: str, from_name: str, to_email: str, subject: str, body: str,
         reply_to: str | None = None, headers: dict | None = None,
         attempt: int = 1, message_id: str | None = None,
         include_booking: bool = False) -> dict:
    """Returns {ok, provider_id, status, detail, domain, pool_mode, pool_note}.

    Never raises. `message_id` is the stable identity of this send (the row id the
    caller is about to write); it is what makes the pool pick reproducible, so
    pass it whenever the caller has one.

    `include_booking` is for outbound messages to a prospect: it appends the
    optional scheduling link as plain text if the caller's body does not already
    carry it. Off by default so internal forwards (reply notifications) never get
    a link meant for the prospect.
    """
    settings = get_settings()
    if include_booking:
        from . import ai  # local import: keeps the transport independent at load time

        body = ai.ensure_booking(body)

    # The pool decides the domain and may rewrite the mailbox; the caller's
    # address stays the reference point so retries do not ratchet the domain.
    asked_from = from_email
    pick = choose_domain(message_id, sender=asked_from)
    domain = pick["domain"]
    from_email = pick["from_email"] or asked_from
    routed = {"domain": pick["domain"], "from_email": from_email,
              "pool_mode": pick["mode"], "pool_note": pick["note"]}

    if settings.dry_run:
        outbox = _outbox()
        outbox.mkdir(parents=True, exist_ok=True)
        mid = f"dry-{uuid.uuid4().hex[:12]}"
        (outbox / f"{mid}.json").write_text(json.dumps({
            "from": f"{from_name} <{from_email}>",
            "to": to_email,
            "subject": subject,
            "body": body,
            "headers": headers or {},
            "sending_domain": pick["domain"],
            "pool_note": pick["note"],
        }, indent=2))
        return {"ok": True, "provider_id": mid, "status": "dry_run",
                "detail": "written to outbox", **routed}

    key = settings.mailgun_api_key
    if not domain or not key:
        return {"ok": False, "provider_id": None, "status": "unconfigured",
                "detail": "no sending domain / MAILGUN_API_KEY missing", **routed}

    fields = {
        "from": f"{from_name} <{from_email}>",
        "to": to_email,
        "subject": subject,
        "text": body,
        "o:tag": "localreach",
    }
    reply = reply_to or settings.mailgun_reply_to
    if reply:
        fields["h:Reply-To"] = reply
    for k, v in (headers or {}).items():
        fields[f"h:{k}"] = v
    data = urllib.parse.urlencode(fields).encode()
    auth = urllib.parse.quote(f"api:{key}")
    req = urllib.request.Request(
        f"{settings.mailgun_api_base}/{domain}/messages",
        data=data,
        headers={"Authorization": f"Basic {auth}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            payload = json.loads(r.read())
        return {"ok": True, "provider_id": payload.get("id"), "status": "accepted",
                "detail": payload.get("message", ""), **routed}
    except urllib.error.HTTPError as e:
        detail = f"HTTP {e.code}: {e.read()[:400]!r}"
        if e.code in RETRY_STATUS and attempt < 3:
            time.sleep(1.5 * attempt)
            return send(asked_from, from_name, to_email, subject, body,
                        reply_to, headers, attempt + 1, message_id=message_id)
        return {"ok": False, "provider_id": None, "status": "failed", "detail": detail, **routed}
    except Exception as e:  # noqa: BLE001 - network errors must not crash the worker
        if attempt < 3:
            time.sleep(1.5 * attempt)
            return send(asked_from, from_name, to_email, subject, body,
                        reply_to, headers, attempt + 1, message_id=message_id)
        return {"ok": False, "provider_id": None, "status": "failed", "detail": str(e), **routed}
