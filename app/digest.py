"""The weekly digest: what happened this period, and what to do about it.

Resquared sends a Monday digest. Ours is built from this app's own tables and
nothing else: every figure below comes from one named query in `QUERIES`, so an
operator who disagrees with a number can read the SQL that produced it. There
are no benchmarks, targets or industry averages anywhere in this module - the
only comparison a digest line makes is against zero, or against an earlier
number this app actually stored.

Two rules shape the output:

  * A period with no activity says exactly that. Zero sends and zero replies is
    a report of a week that did not run, not a clean scorecard.
  * The "do this next" list is ranked by how many records each action unblocks,
    because that is the only impact measure this app can compute from its own
    data today. Nothing is estimated and nothing is weighted by a made-up
    multiplier.

Rendering is pure: `render_text` and `render_html` take the dict `collect`
produced and return a string. No clock, no database, no settings - the same
fixture renders byte-identically every time. Sending is a separate function,
`send_digest`, and it refuses to do anything while `DRY_RUN` is on.

What this module deliberately does not do: schedule itself, add industry
benchmarks, or render a PDF. Those are other people's jobs.
"""

from __future__ import annotations

import html as _html
from datetime import date, timedelta
from typing import Any

from . import mailer

# Window definitions. "Sends" and "replies" are message rows created inside the
# period cast: the row is written at the moment the app acted, so created_at is
# the only timestamp that exists for both dry-run and real sends.
QUERIES: dict[str, str] = {
    "sends": (
        "SELECT COUNT(*) AS n FROM messages"
        " WHERE workspace_id = ? AND direction = 'outbound'"
        " AND created_at >= ? AND created_at < ?"
    ),
    # A reply is an inbound message row. The provider webhook writes one row per
    # inbound event, so a redelivered webhook does not become a second reply.
    "replies": (
        "SELECT COUNT(*) AS n FROM messages"
        " WHERE workspace_id = ? AND direction = 'inbound'"
        " AND created_at >= ? AND created_at < ?"
    ),
    # Hard bounces are provider `failed` events, deduplicated by the message
    # they belong to: Mailgun retries an event and one bad address must not
    # count as two bounces.
    "bounces": (
        "SELECT COUNT(DISTINCT m.id) AS n FROM events e"
        " JOIN messages m ON m.provider_id = e.message_id"
        " WHERE e.type = 'failed' AND m.workspace_id = ?"
        " AND e.created_at >= ? AND e.created_at < ?"
    ),
    "new_prospects": (
        "SELECT COUNT(*) AS n FROM campaign_prospects"
        " WHERE workspace_id = ? AND created_at >= ? AND created_at < ?"
    ),
    # Coverage is a stock, not a flow: it describes every prospect the workspace
    # has right now, which is what decides whether the next send can reach
    # anybody. Existence checks mirror `routes_discovery._coverage_counts`; that
    # helper lives behind an HTTP router and this module must stay importable
    # from a script.
    "coverage": (
        "SELECT COUNT(*) AS prospects,"
        " COALESCE(SUM(EXISTS(SELECT 1 FROM contacts ct"
        "   WHERE ct.business_id = p.business_id AND ct.email IS NOT NULL"
        "   AND TRIM(ct.email) <> '')), 0) AS with_email,"
        " COALESCE(SUM(EXISTS(SELECT 1 FROM contacts ct"
        "   WHERE ct.business_id = p.business_id AND ct.phone IS NOT NULL"
        "   AND TRIM(ct.phone) <> '')), 0) AS with_phone,"
        " COALESCE(SUM(EXISTS(SELECT 1 FROM contacts ct"
        "   WHERE ct.business_id = p.business_id AND ct.email IS NOT NULL"
        "   AND TRIM(ct.email) <> '')"
        "   AND EXISTS(SELECT 1 FROM contacts ct"
        "   WHERE ct.business_id = p.business_id AND ct.phone IS NOT NULL"
        "   AND TRIM(ct.phone) <> '')), 0) AS with_both,"
        " COALESCE(SUM(b.enrich_attempted_at IS NULL"
        "   AND NOT EXISTS(SELECT 1 FROM contacts ct WHERE ct.business_id = p.business_id)), 0)"
        "   AS neither_unattempted"
        " FROM campaign_prospects p JOIN businesses b ON b.id = p.business_id"
        " WHERE p.workspace_id = ?"
    ),
    # A discovered prospect nobody enrolled is discovery work that never turned
    # into outreach. Counted per business so two campaigns finding the same
    # company does not double the number of people to mail.
    "new_prospects_unenrolled": (
        "SELECT COUNT(DISTINCT p.business_id) AS n FROM campaign_prospects p"
        " WHERE p.workspace_id = ? AND p.created_at >= ? AND p.created_at < ?"
        " AND NOT EXISTS (SELECT 1 FROM enrollments e"
        "   JOIN sequences s ON s.id = e.sequence_id"
        "   WHERE e.business_id = p.business_id AND s.workspace_id = ?)"
    ),
    # "Nothing went out while work is queued" is the most expensive failure a
    # digest can leave unsaid, so it needs the size of the queue behind it.
    "active_enrollments": (
        "SELECT COUNT(*) AS n FROM enrollments e"
        " JOIN sequences s ON s.id = e.sequence_id"
        " WHERE s.workspace_id = ? AND e.status = 'active'"
    ),
}

# Impact ties are broken by this order, so the same numbers always produce the
# same list. Lower sorts first.
_ACTION_PRIORITY = {
    "stalled_sender": 0,
    "start_outreach": 1,
    "enrich_uncontactable": 2,
    "rework_copy": 3,
    "clean_bounces": 4,
}


def _count(conn, sql: str, params: tuple) -> int:
    row = conn.execute(sql, params).fetchone()
    return int(row["n"] or 0) if row is not None else 0


def _pct(part: int, whole: int) -> float | None:
    """One decimal, or None when there is no denominator to divide by.

    None is rendered as "n/a", never as 0.0%: "we sent nothing" and "nobody
    replied" are different facts and the digest must not merge them.
    """
    if not whole:
        return None
    return round(100.0 * part / whole, 1)


def _exclusive(end: str) -> str:
    """Turn an inclusive ISO date into the exclusive bound the queries compare against.

    A bare `YYYY-MM-DD` end means "through that day", and `created_at` is a full
    ISO timestamp, so the bound has to be the next midnight or the last day's
    rows fall outside the window. A timestamp end is passed through unchanged.
    """
    if len(end) == 10 and "T" not in end:
        return (date.fromisoformat(end) + timedelta(days=1)).isoformat()
    return end


def collect(conn, workspace_id: str, start: str, end: str) -> dict[str, Any]:
    """Every number the digest shows, from the stored queries in `QUERIES`.

    `start` and `end` are inclusive ISO dates or timestamps: `end` names the
    last day in the period, and `_exclusive` converts it to the half-open bound
    the SQL uses so consecutive periods never double-count a boundary row.
    """
    ws = conn.execute(
        "SELECT id, name, slug FROM workspaces WHERE id = ?", (workspace_id,)
    ).fetchone()
    if ws is None:
        raise ValueError(f"workspace {workspace_id!r} does not exist")

    end_ts = _exclusive(end)
    sends = _count(conn, QUERIES["sends"], (workspace_id, start, end_ts))
    replies = _count(conn, QUERIES["replies"], (workspace_id, start, end_ts))
    bounces = _count(conn, QUERIES["bounces"], (workspace_id, start, end_ts))
    new_prospects = _count(conn, QUERIES["new_prospects"], (workspace_id, start, end_ts))
    unenrolled = _count(
        conn, QUERIES["new_prospects_unenrolled"], (workspace_id, start, end_ts, workspace_id)
    )
    active = _count(conn, QUERIES["active_enrollments"], (workspace_id,))

    cov = conn.execute(QUERIES["coverage"], (workspace_id,)).fetchone()
    prospects = int(cov["prospects"] or 0) if cov is not None else 0
    with_email = int(cov["with_email"] or 0) if cov is not None else 0
    with_phone = int(cov["with_phone"] or 0) if cov is not None else 0
    with_both = int(cov["with_both"] or 0) if cov is not None else 0
    unattempted = int(cov["neither_unattempted"] or 0) if cov is not None else 0
    contactable = with_email + with_phone - with_both
    uncontactable = prospects - contactable

    metrics = {
        "sends": sends,
        "replies": replies,
        "reply_rate": _pct(replies, sends),
        "bounces": bounces,
        "new_prospects": new_prospects,
        "prospects": prospects,
        "contactable": contactable,
        "coverage_pct": _pct(contactable, prospects),
        "uncontactable": uncontactable,
        "uncontactable_unattempted": unattempted,
        "new_prospects_unenrolled": unenrolled,
        "active_enrollments": active,
    }
    digest = {
        "workspace": {"id": ws["id"], "name": ws["name"], "slug": ws["slug"]},
        "period": {"start": start, "end": end},
        "metrics": metrics,
        "has_activity": bool(sends or replies or bounces or new_prospects),
        "actions": _actions(metrics),
    }
    return digest


def _actions(m: dict[str, Any]) -> list[dict[str, Any]]:
    """The top 3 things to fix, ranked by records affected.

    Each candidate exists only when its underlying count is non-zero and its
    detail sentence quotes the count that justified it. No thresholds, no
    benchmarks: a rule fires on "N > 0" or "0 replies from N sends" and the
    impact is that same N, in records.
    """
    candidates: list[dict[str, Any]] = []

    if m["sends"] == 0 and m["active_enrollments"] > 0:
        n = m["active_enrollments"]
        candidates.append({
            "key": "stalled_sender",
            "title": f"Nothing was sent while {n} enrollment{'s' if n != 1 else ''} sit active",
            "detail": "The queue has work and no message left the building. Check the send worker and the sequence status before anything else.",
            "impact": n,
        })
    if m["new_prospects_unenrolled"] > 0:
        n = m["new_prospects_unenrolled"]
        candidates.append({
            "key": "start_outreach",
            "title": f"Enroll {n} new prospect{'s' if n != 1 else ''} that no sequence is touching",
            "detail": "Discovered this period and never enrolled. Discovery without outreach is a list, not a pipeline.",
            "impact": n,
        })
    if m["uncontactable"] > 0:
        n = m["uncontactable"]
        looked = n - m["uncontactable_unattempted"]
        candidates.append({
            "key": "enrich_uncontactable",
            "title": f"Enrich {n} prospect{'s' if n != 1 else ''} with no email and no phone",
            "detail": (
                f"{m['uncontactable_unattempted']} never looked at, {looked} looked at and printed nothing. "
                "Neither group can be mailed or called until a contact path exists."
            ),
            "impact": n,
        })
    if m["sends"] > 0 and m["replies"] == 0:
        n = m["sends"]
        candidates.append({
            "key": "rework_copy",
            "title": f"Rewrite the sequence: {n} send{'s' if n != 1 else ''}, 0 replies",
            "detail": "This is the period's observed result, not a benchmark. Read one sent message and one prospect's site before changing anything.",
            "impact": n,
        })
    if m["bounces"] > 0:
        n = m["bounces"]
        candidates.append({
            "key": "clean_bounces",
            "title": f"Suppress {n} bounced address{'es' if n != 1 else ''}",
            "detail": "Hard failures the provider webhook recorded. Send to them again and the domain pays for it.",
            "impact": n,
        })

    candidates.sort(key=lambda a: (-a["impact"], _ACTION_PRIORITY[a["key"]]))
    return candidates[:3]


def subject(digest: dict[str, Any]) -> str:
    """Deterministic subject line for the email."""
    m, p, ws = digest["metrics"], digest["period"], digest["workspace"]
    span = f"{p['start']} to {p['end']}"
    if not digest["has_activity"]:
        return f"Weekly digest: no activity {span} ({ws['name']})"
    return (
        f"Weekly digest: {m['sends']} sends, {m['replies']} replies"
        f" ({span}, {ws['name']})"
    )


def _headline(digest: dict[str, Any]) -> str:
    p, ws = digest["period"], digest["workspace"]
    return f"Weekly digest - {ws['name']} ({p['start']} to {p['end']})"


def _fmt_pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1f}%"


def render_text(digest: dict[str, Any]) -> str:
    """Plain text, fixed-width headings, no clock - same dict, same bytes."""
    m = digest["metrics"]
    out = [_headline(digest), "=" * len(_headline(digest)), ""]

    if not digest["has_activity"]:
        out.append(
            "No activity in this period: 0 sends, 0 replies, 0 new prospects,"
            " 0 hard bounces."
        )
        out.append(
            "That is not a clean week to celebrate - nothing ran. Check the"
            " sequences and the send worker before reading anything into these numbers."
        )
        if m["active_enrollments"]:
            n = m["active_enrollments"]
            out.append(
                f"{n} enrollment{'s' if n != 1 else ''} {'are' if n != 1 else 'is'} active"
                " and nothing was sent: the queue is stalled, not quiet."
            )
        return "\n".join(out) + "\n"

    out.append(f"Sends: {m['sends']}")
    out.append(f"Replies: {m['replies']}")
    out.append(f"Reply rate: {_fmt_pct(m['reply_rate'])}")
    out.append(f"Hard bounces: {m['bounces']}")
    out.append(f"New prospects: {m['new_prospects']}")
    out.append(
        "Enrichment coverage: "
        f"{_fmt_pct(m['coverage_pct'])} ({m['contactable']} of {m['prospects']} prospects contactable)"
    )
    out.append("")
    out.append("Top actions, ranked by expected impact (records affected)")
    out.append("-------------------------------------------------------")
    if not digest["actions"]:
        out.append(
            "No action is pending: nothing new is unenrolled, every prospect has a"
            " contact path, and the period's sends drew replies."
        )
    else:
        for i, action in enumerate(digest["actions"], 1):
            out.append(f"{i}. {action['title']} (impact: {action['impact']})")
            out.append(f"   {action['detail']}")
    return "\n".join(out) + "\n"


def _esc(value: Any) -> str:
    return _html.escape(str(value), quote=True)


def render_html(digest: dict[str, Any]) -> str:
    """HTML body. Every dynamic string is escaped; layout is inline-styled."""
    m = digest["metrics"]
    e = _esc
    parts = [
        "<!doctype html>",
        '<html lang="en"><head><meta charset="utf-8">',
        f"<title>{e(_headline(digest))}</title></head>",
        '<body style="font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;'
        'color:#1f2933;max-width:640px;margin:24px auto;line-height:1.5">',
        f"<h1 style=\"font-size:20px;margin:0 0 4px\">{e(digest['workspace']['name'])}</h1>",
        f"<p style=\"margin:0 0 20px;color:#52606d\">Weekly digest"
        f" &middot; {e(digest['period']['start'])} to {e(digest['period']['end'])}</p>",
    ]

    if not digest["has_activity"]:
        parts.append(
            '<p style="padding:12px 16px;background:#fff3e0;border-left:4px solid #e65100">'
            "<strong>No activity in this period.</strong> 0 sends, 0 replies,"
            " 0 new prospects, 0 hard bounces. That is not a clean week to celebrate"
            " &mdash; nothing ran. Check the sequences and the send worker before"
            " reading anything into these numbers.</p>"
        )
        if m["active_enrollments"]:
            n = m["active_enrollments"]
            parts.append(
                f"<p><strong>{n} enrollment{'s' if n != 1 else ''} "
                f"{'are' if n != 1 else 'is'} active and nothing was sent:</strong>"
                " the queue is stalled, not quiet.</p>"
            )
        parts.append("</body></html>")
        return "\n".join(parts) + "\n"

    parts.append('<table role="presentation" style="border-collapse:collapse;width:100%">')
    for label, value in (
        ("Sends", str(m["sends"])),
        ("Replies", str(m["replies"])),
        ("Reply rate", _fmt_pct(m["reply_rate"])),
        ("Hard bounces", str(m["bounces"])),
        ("New prospects", str(m["new_prospects"])),
        (
            "Enrichment coverage",
            f"{_fmt_pct(m['coverage_pct'])} ({m['contactable']} of {m['prospects']} prospects contactable)",
        ),
    ):
        parts.append(
            '<tr><td style="padding:4px 12px 4px 0;color:#52606d">' + e(label) + "</td>"
            '<td style="padding:4px 0;font-weight:600">' + e(value) + "</td></tr>"
        )
    parts.append("</table>")

    parts.append('<h2 style="font-size:16px;margin:28px 0 8px">Top actions</h2>')
    parts.append('<p style="margin:0 0 12px;color:#52606d">Ranked by expected impact: records affected.</p>')
    if not digest["actions"]:
        parts.append(
            "<p>No action is pending: nothing new is unenrolled, every prospect has a"
            " contact path, and the period's sends drew replies.</p>"
        )
    else:
        parts.append('<ol style="margin:0;padding-left:20px">')
        for action in digest["actions"]:
            parts.append(
                f"<li style=\"margin-bottom:10px\"><strong>{e(action['title'])}</strong>"
                f" <span style=\"color:#52606d\">(impact: {e(action['impact'])})</span><br>"
                f"{e(action['detail'])}</li>"
            )
        parts.append("</ol>")
    parts.append("</body></html>")
    return "\n".join(parts) + "\n"


def render(digest: dict[str, Any]) -> dict[str, Any]:
    """Both bodies plus the subject, so a caller never renders half a message."""
    return {
        "subject": subject(digest),
        "text": render_text(digest),
        "html": render_html(digest),
    }


def send_digest(settings, to_email: str, subject_line: str, text: str) -> dict[str, Any]:
    """Deliver one rendered digest. Returns a result dict; never raises.

    `DRY_RUN` short-circuits before the transport is touched, so a dry digest
    cannot write an outbox file that a later reader mistakes for a real send.
    The HTML body is a rendering concern; `mailer.send` builds only the text
    part, so the text body is what gets delivered.
    """
    if settings.dry_run:
        return {
            "sent": False,
            "dry_run": True,
            "status": "dry_run",
            "detail": "DRY_RUN=1: digest rendered but not sent",
        }
    sender = (getattr(settings, "mailgun_sender", "") or "").strip()
    if not sender:
        return {
            "sent": False,
            "dry_run": False,
            "status": "unconfigured",
            "detail": "MAILGUN_SENDER is unset; no digest sent",
        }
    result = mailer.send(
        sender,
        getattr(settings, "mailgun_sender_name", "") or "",
        to_email,
        subject_line,
        text,
    )
    return {
        "sent": bool(result.get("ok")),
        "dry_run": False,
        "status": result.get("status", "unknown"),
        "provider_id": result.get("provider_id"),
        "detail": result.get("detail", ""),
    }


def workspace_or_first(conn, slug_or_id: str = "") -> dict[str, Any]:
    """Resolve `--workspace` (slug or id), defaulting to the oldest workspace."""
    if slug_or_id:
        row = conn.execute(
            "SELECT id, name, slug FROM workspaces WHERE id = ? OR slug = ?",
            (slug_or_id, slug_or_id),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT id, name, slug FROM workspaces ORDER BY created_at LIMIT 1"
        ).fetchone()
    if row is None:
        raise LookupError(slug_or_id or "no workspace exists yet")
    return dict(row)
