"""Operator dashboard + the read-only views it needs.

The dashboard is a single static HTML file served at `/` — no build step, no
node_modules, nothing to keep in sync with the API. It authenticates with the
same bearer token as the API, so there is exactly one credential and one trust
boundary. `/identity` keeps the machine-readable service card that uptime
monitoring and deploy checks assert against.

The views here are read-only on purpose: every mutation still goes through the
existing `/api/*` routes, so the dashboard cannot become a second, divergent
write path. The one write that lives here is inbox read state: "this human
opened this reply" is UI state, not domain data, and it has no other owner.
"""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from . import ai, compliance, mailer
from .config import get_settings
from .db import connect, new_id, rows, utcnow

_INDEX = Path(__file__).resolve().parent / "static" / "index.html"

# Public: the shell is inert until a token is supplied, and it contains no data.
public = APIRouter(tags=["ui"])
# Authenticated: these are mounted under the same bearer-token dependency as /api.
router = APIRouter(prefix="/api", tags=["views"])


@public.get("/", response_class=HTMLResponse)
def dashboard() -> HTMLResponse:
    """The operator UI. Read per request so a deploy never serves a stale shell.

    `no-store` matters as much as the per-request read: without a Cache-Control the
    browser is free to reuse the previous shell after a deploy, which reads as "the
    fix did not work" while the server is in fact serving the new code.
    """
    return HTMLResponse(
        _INDEX.read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-store, must-revalidate"},
    )


@router.get("/overview")
def overview(workspace_id: str) -> dict:
    """One query set for the numbers a person actually looks at first.

    Deliberately excludes anything that costs a provider call: this endpoint is
    polled by the dashboard and must stay cheap.
    """
    settings = get_settings()
    conn = connect()
    try:
        ws = conn.execute("SELECT * FROM workspaces WHERE id = ?", (workspace_id,)).fetchone()
        if not ws:
            raise HTTPException(404, "workspace not found")

        biz = conn.execute("SELECT COUNT(*) AS n FROM businesses").fetchone()["n"]
        # "Leads" must count prospect relationships, never the company registry: a client
        # is a businesses row too, so counting businesses reported 2 "leads" on an empty
        # database and made a completed wipe look like it had failed.
        leads = conn.execute(
            "SELECT COUNT(*) AS n FROM client_leads WHERE workspace_id = ?", (workspace_id,),
        ).fetchone()["n"]
        clients = conn.execute(
            "SELECT COUNT(*) AS n FROM workspace_clients WHERE workspace_id = ? AND status = 'active'",
            (workspace_id,),
        ).fetchone()["n"]
        # Contacts belong to leads, so scope them to this workspace's lead set. Counting
        # every contact row made the tile describe other workspaces' data.
        contacts = conn.execute(
            """SELECT COUNT(*) AS total,
                      COALESCE(SUM(email IS NOT NULL), 0) AS with_email,
                      COALESCE(SUM(email_status = 'verified'), 0) AS verified
               FROM contacts
               WHERE business_id IN (
                   SELECT business_id FROM client_leads WHERE workspace_id = ?
               )""",
            (workspace_id,),
        ).fetchone()
        seqs = conn.execute(
            """SELECT COUNT(*) AS total, COALESCE(SUM(status = 'active'), 0) AS active
               FROM sequences WHERE workspace_id = ?""", (workspace_id,),
        ).fetchone()
        enr = rows(conn.execute(
            """SELECT e.status AS status, COUNT(*) AS n FROM enrollments e
               JOIN sequences s ON s.id = e.sequence_id
               WHERE s.workspace_id = ? GROUP BY e.status""", (workspace_id,),
        ))
        msg = rows(conn.execute(
            """SELECT direction, COALESCE(provider_status, 'unknown') AS provider_status, COUNT(*) AS n
               FROM messages WHERE workspace_id = ? GROUP BY direction, provider_status""",
            (workspace_id,),
        ))
        suppressions = conn.execute(
            "SELECT COUNT(*) AS n FROM suppressions WHERE workspace_id = ?", (workspace_id,),
        ).fetchone()["n"]
        lists = conn.execute(
            "SELECT COUNT(*) AS n FROM lists WHERE workspace_id = ?", (workspace_id,),
        ).fetchone()["n"]
        tasks = conn.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE workspace_id = ? AND status = 'open'", (workspace_id,),
        ).fetchone()["n"]
        recent = rows(conn.execute(
            """SELECT m.id, m.to_email, m.subject, m.provider_status, m.direction, m.created_at,
                      b.name AS business_name
               FROM messages m LEFT JOIN businesses b ON b.id = m.business_id
               WHERE m.workspace_id = ? ORDER BY m.created_at DESC LIMIT 8""", (workspace_id,),
        ))
        activity = recent_activity(conn, workspace_id)

        sent = sum(r["n"] for r in msg if r["direction"] == "outbound")
        replies = sum(r["n"] for r in msg if r["direction"] == "inbound")
        return {
            "workspace": dict(ws),
            "dry_run": settings.dry_run,
            "sender": settings.mailgun_sender,
            "counts": {
                "businesses": biz,
                "leads": leads,
                "clients": clients,
                "contacts": contacts["total"],
                "contacts_with_email": contacts["with_email"],
                "contacts_verified": contacts["verified"],
                "sequences": seqs["total"],
                "sequences_active": seqs["active"],
                "suppressions": suppressions,
                "lists": lists,
                "open_tasks": tasks,
                "sent": sent,
                "replies": replies,
            },
            "enrollment_status": {r["status"]: r["n"] for r in enr},
            "message_status": {f"{r['direction']}:{r['provider_status']}": r["n"] for r in msg},
            "recent": recent,
            "activity": activity,
        }
    finally:
        conn.close()


@router.get("/suppressions")
def list_suppressions(workspace_id: str) -> list[dict]:
    """Who has opted out. The Overview tile counts them; this is the list behind it."""
    conn = connect()
    try:
        return rows(conn.execute(
            """SELECT id, email, domain, reason, scope, note, created_at
               FROM suppressions WHERE workspace_id = ?
               ORDER BY created_at DESC LIMIT 200""", (workspace_id,),
        ))
    finally:
        conn.close()


class SuppressionIn(BaseModel):
    workspace_id: str
    email: str
    reason: str = "manual"
    scope: str = "workspace"
    note: str | None = None


@router.post("/suppressions")
def create_suppression(body: SuppressionIn) -> dict:
    """Add an opt-out from the dashboard; the compliance layer owns the escalation rules."""
    email = body.email.strip().lower()
    if "@" not in email or email.startswith("@") or email.endswith("@"):
        raise HTTPException(422, "enter a valid email address")
    if body.scope not in {"workspace", "domain", "global"}:
        raise HTTPException(422, "scope must be workspace, domain or global")
    if body.reason not in {"manual", "legal", "unsubscribed", "complained", "hard_bounce"}:
        raise HTTPException(422, "unknown suppression reason")
    compliance.add_suppression(body.workspace_id, email, body.reason, body.scope,
                               (body.note or "").strip() or None)
    conn = connect()
    try:
        row = conn.execute(
            """SELECT id, email, domain, reason, scope, note, created_at
               FROM suppressions WHERE workspace_id = ? AND email = ?""",
            (body.workspace_id, email),
        ).fetchone()
        return dict(row) if row else {}
    finally:
        conn.close()


@router.delete("/suppressions/{suppression_id}")
def delete_suppression(suppression_id: str, workspace_id: str) -> dict:
    """Remove a manual suppression from one workspace, never another tenant's row."""
    conn = connect()
    try:
        cur = conn.execute(
            "DELETE FROM suppressions WHERE id = ? AND workspace_id = ?",
            (suppression_id, workspace_id),
        )
        conn.commit()
        if not cur.rowcount:
            raise HTTPException(404, "suppression not found")
        return {"deleted": suppression_id}
    finally:
        conn.close()


@router.get("/events")
def list_events(workspace_id: str, limit: int = 50) -> list[dict]:
    """Delivery events (delivered / bounced / complained / unsubscribed)."""
    conn = connect()
    try:
        return rows(conn.execute(
            """SELECT e.*, m.subject, m.to_email
               FROM events e LEFT JOIN messages m ON m.id = e.message_id
               JOIN messages w ON w.id = e.message_id AND w.workspace_id = ?
               ORDER BY e.created_at DESC LIMIT ?""", (workspace_id, limit),
        ))
    finally:
        conn.close()


# --- recent activity -------------------------------------------------------
# "Recent activity" used to read the outbox, so a workspace that had never sent
# an email looked dead even while research was running and leads were landing.
# Every table that records a human-visible action reports into one feed here.
# One query per source with an identical shape; the merge happens in Python so
# ordering stays exact and a slow source can be tuned without touching the rest.
_ACTIVITY_SQL = (
    # email sent
    """SELECT m.created_at AS at, 'email' AS kind, 'outbox' AS view, m.id AS ref,
              'Email to ' || COALESCE(b.name, m.to_email, 'a prospect') AS title,
              COALESCE(NULLIF(m.subject, ''), '(no subject)') || ' · ' ||
              COALESCE(m.provider_status, 'queued') AS detail
         FROM messages m LEFT JOIN businesses b ON b.id = m.business_id
        WHERE m.workspace_id = ? AND m.direction = 'outbound'
        ORDER BY m.created_at DESC LIMIT 6""",
    # reply received
    """SELECT m.created_at AS at, 'reply' AS kind, 'outbox' AS view, m.id AS ref,
              'Reply from ' || COALESCE(b.name, m.to_email, 'a prospect') AS title,
              COALESCE(NULLIF(m.subject, ''), '(no subject)') ||
              COALESCE(' · intent: ' || m.intent, '') AS detail
         FROM messages m LEFT JOIN businesses b ON b.id = m.business_id
        WHERE m.workspace_id = ? AND m.direction = 'inbound'
        ORDER BY m.created_at DESC LIMIT 6""",
    # research finished (or failed)
    """SELECT COALESCE(q.finished_at, q.requested_at) AS at, 'research' AS kind,
              'research' AS view, q.id AS ref,
              'Researched ' || q.domain AS title,
              CASE WHEN q.status = 'error'
                   THEN 'failed: ' || COALESCE(q.error, 'unknown error')
                   ELSE (SELECT COUNT(*) FROM research_leads rl WHERE rl.queue_id = q.id)
                        || ' lead(s) found' END AS detail
         FROM research_queue q
        WHERE q.workspace_id = ? AND q.status IN ('done', 'error')
        ORDER BY at DESC LIMIT 6""",
    # lead assigned to a client
    """SELECT cl.created_at AS at, 'lead' AS kind, 'leads' AS view, cl.business_id AS ref,
              COALESCE(pb.name, 'A prospect') || ' → ' || COALESCE(cb.name, 'a client') AS title,
              'origin ' || cl.origin || COALESCE(' · fit ' || cl.fit, '') AS detail
         FROM client_leads cl
         JOIN businesses pb ON pb.id = cl.business_id
         JOIN businesses cb ON cb.id = cl.client_business_id
        WHERE cl.workspace_id = ?
        ORDER BY cl.created_at DESC LIMIT 6""",
    # client registered
    """SELECT wc.created_at AS at, 'client' AS kind, 'leads' AS view, wc.business_id AS ref,
              'Client added: ' || COALESCE(b.name, 'unnamed') AS title,
              COALESCE(NULLIF(b.domain, ''), 'no domain') || COALESCE(' · ' || wc.source, '') AS detail
         FROM workspace_clients wc JOIN businesses b ON b.id = wc.business_id
        WHERE wc.workspace_id = ?
        ORDER BY wc.created_at DESC LIMIT 6""",
    # contact discovered
    """SELECT c.created_at AS at, 'contact' AS kind, 'leads' AS view, c.business_id AS ref,
              'Contact at ' || COALESCE(b.name, 'a prospect') AS title,
              COALESCE(NULLIF(c.email, ''), 'no email') ||
              COALESCE(' · ' || c.title, '') || COALESCE(' · ' || c.email_status, '') AS detail
         FROM contacts c JOIN businesses b ON b.id = c.business_id
        WHERE c.business_id IN (SELECT business_id FROM client_leads WHERE workspace_id = ?)
        ORDER BY c.created_at DESC LIMIT 6""",
    # sequence created
    """SELECT s.created_at AS at, 'sequence' AS kind, 'sequences' AS view, s.id AS ref,
              'Sequence: ' || s.name AS title, 'status ' || s.status AS detail
         FROM sequences s WHERE s.workspace_id = ?
        ORDER BY s.created_at DESC LIMIT 4""",
    # enrollment created
    """SELECT e.created_at AS at, 'enrolled' AS kind, 'sequences' AS view, e.sequence_id AS ref,
              COALESCE(b.name, 'A lead') || ' enrolled in ' || s.name AS title,
              'step ' || e.current_step || ' · ' || e.status AS detail
         FROM enrollments e JOIN sequences s ON s.id = e.sequence_id
         LEFT JOIN businesses b ON b.id = e.business_id
        WHERE s.workspace_id = ?
        ORDER BY e.created_at DESC LIMIT 6""",
    # manual task completed
    """SELECT COALESCE(t.completed_at, t.created_at) AS at, 'task' AS kind, 'overview' AS view,
              t.id AS ref,
              UPPER(t.kind) || ' task done' || COALESCE(' · ' || b.name, '') AS title,
              COALESCE(NULLIF(t.notes, ''), 'no notes') AS detail
         FROM tasks t LEFT JOIN businesses b ON b.id = t.business_id
        WHERE t.workspace_id = ? AND t.status = 'done'
        ORDER BY at DESC LIMIT 4""",
    # opt-out
    """SELECT s.created_at AS at, 'optout' AS kind, 'leads' AS view, s.id AS ref,
              'Opted out: ' || s.email AS title,
              s.reason || ' · scope ' || s.scope AS detail
         FROM suppressions s WHERE s.workspace_id = ?
        ORDER BY s.created_at DESC LIMIT 4""",
    # saved list
    """SELECT l.created_at AS at, 'list' AS kind, 'leads' AS view, l.id AS ref,
              'List saved: ' || l.name AS title,
              (SELECT COUNT(*) FROM list_members lm WHERE lm.list_id = l.id) || ' members' AS detail
         FROM lists l WHERE l.workspace_id = ?
        ORDER BY l.created_at DESC LIMIT 4""",
)


def recent_activity(conn, workspace_id: str, limit: int = 14) -> list[dict]:
    """Merge every source that records a visible action into one time-ordered feed."""
    items: list[dict] = []
    for sql in _ACTIVITY_SQL:
        try:
            items.extend(dict(r) for r in conn.execute(sql, (workspace_id,)).fetchall())
        except Exception:  # a missing optional table must not blank the dashboard
            continue
    items.sort(key=lambda r: str(r.get("at") or ""), reverse=True)
    # One import or one bulk assignment can produce a dozen identical rows and
    # bury the send, reply and opt-out a marketer actually needs to see. Cap the
    # feed at two rows per kind so it reads like a timeline, not a log dump.
    seen: dict[str, int] = {}
    out: list[dict] = []
    for r in items:
        k = str(r.get("kind") or "?")
        if seen.get(k, 0) >= 2:
            continue
        seen[k] = seen.get(k, 0) + 1
        out.append(r)
        if len(out) >= limit:
            break
    return out


@router.get("/sequences")
def list_sequences(workspace_id: str | None = None) -> list[dict]:
    """Sequences with the counters the list view needs, in one round trip."""
    conn = connect()
    try:
        where, args = ("WHERE s.workspace_id = ?", [workspace_id]) if workspace_id else ("", [])
        return rows(conn.execute(
            f"""SELECT s.*,
                  (SELECT COUNT(*) FROM sequence_steps st
                     WHERE st.sequence_id = s.id AND st.variant_of IS NULL) AS steps,
                  (SELECT COUNT(*) FROM enrollments e
                     WHERE e.sequence_id = s.id AND e.status = 'active') AS active,
                  (SELECT COUNT(*) FROM enrollments e
                     WHERE e.sequence_id = s.id) AS enrolled,
                  (SELECT COUNT(*) FROM messages m JOIN enrollments e ON e.id = m.enrollment_id
                     WHERE e.sequence_id = s.id AND m.direction = 'outbound') AS sent
                FROM sequences s {where} ORDER BY s.created_at DESC""", args,
        ))
    finally:
        conn.close()


_STEP_NOT_SENT_STATUSES = ("failed", "unconfigured")


def step_counts(conn, sequence_id: str) -> dict[int, dict]:
    """Per-step sent / replies pulled from the messages the step produced.

    Attribution mirrors `schedule.variant_arms` so the detail view and the
    per-variant report can never disagree about what counts as a send or a
    reply:

      * sent — outbound message rows on an enrollment of this sequence, grouped
        by the step order that produced them, minus the ones the provider
        refused (`failed`, `unconfigured` never reached an inbox).

      * replies — inbound messages carry no `enrollment_id` or `step_order`
        (the webhook links them to a contact, not to a send), so a reply is
        matched to the send it answers: same contact, received at or after that
        send, one reply per send (EXISTS per send).

    Steps with no sends return sent=0 / replies=0; the caller reports the rate
    as None rather than a misleading 0%.
    """
    not_sent = ",".join("?" * len(_STEP_NOT_SENT_STATUSES))
    out: dict[int, dict] = {}
    for r in rows(conn.execute(
        f"""SELECT m.step_order AS step_order,
                   COUNT(*) AS sent,
                   SUM(CASE WHEN EXISTS (
                         SELECT 1 FROM messages rb
                          WHERE rb.direction = 'inbound'
                            AND rb.contact_id = m.contact_id
                            AND COALESCE(rb.received_at, rb.created_at)
                                >= COALESCE(m.sent_at, m.created_at)
                       ) THEN 1 ELSE 0 END) AS replies
              FROM messages m JOIN enrollments e ON e.id = m.enrollment_id
             WHERE e.sequence_id = ? AND m.direction = 'outbound'
               AND m.step_order IS NOT NULL
               AND COALESCE(m.provider_status, '') NOT IN ({not_sent})
             GROUP BY m.step_order""",
        (sequence_id, *_STEP_NOT_SENT_STATUSES),
    )):
        out[int(r["step_order"])] = {
            "sent": int(r["sent"] or 0),
            "replies": int(r["replies"] or 0),
        }
    return out


@router.get("/sequences/{sequence_id}/detail")
def sequence_detail(sequence_id: str) -> dict:
    """Steps with per-step sent/reply/rate, plus enrollment counts.

    `/stats` stays the sequence-total endpoint; this is the human-facing read.
    """
    conn = connect()
    try:
        seq = conn.execute("SELECT * FROM sequences WHERE id = ?", (sequence_id,)).fetchone()
        if not seq:
            raise HTTPException(404, "sequence not found")
        steps = rows(conn.execute(
            """SELECT id, step_order, channel, delay_days, subject_template, body_template
               FROM sequence_steps WHERE sequence_id = ? AND variant_of IS NULL
               ORDER BY step_order""", (sequence_id,),
        ))
        counts = step_counts(conn, sequence_id)
        for st in steps:
            c = counts.get(int(st["step_order"]), {})
            sent = c.get("sent", 0)
            replies = c.get("replies", 0)
            st["sent"] = sent
            st["replies"] = replies
            # No sends means no rate: None is "not sent yet", not 0%.
            st["reply_rate"] = round(replies / sent, 4) if sent else None
        statuses = rows(conn.execute(
            "SELECT status, COUNT(*) AS n FROM enrollments WHERE sequence_id = ? GROUP BY status",
            (sequence_id,),
        ))
        return {**dict(seq), "steps": steps,
                "enrollment_status": {r["status"]: r["n"] for r in statuses}}
    finally:
        conn.close()


@router.get("/messages")
def list_messages(workspace_id: str, limit: int = 50, direction: str | None = None) -> dict:
    """The outbox. This is how an operator sees what the engine would send."""
    limit = max(1, min(limit, 200))
    conn = connect()
    try:
        where = ["m.workspace_id = ?"]
        args: list = [workspace_id]
        if direction:
            where.append("m.direction = ?")
            args.append(direction)
        data = rows(conn.execute(
            f"""SELECT m.id, m.direction, m.to_email, m.from_email, m.subject, m.provider_status,
                       m.step_order, m.created_at, m.sent_at, m.snippet_text,
                       substr(COALESCE(m.body, ''), 1, 160) AS preview,
                       b.name AS business_name, c.full_name AS contact_name
                FROM messages m
                LEFT JOIN businesses b ON b.id = m.business_id
                LEFT JOIN contacts c ON c.id = m.contact_id
                WHERE {' AND '.join(where)}
                ORDER BY m.created_at DESC LIMIT ?""", (*args, limit),
        ))
        total = conn.execute(
            "SELECT COUNT(*) AS n FROM messages WHERE workspace_id = ?", (workspace_id,),
        ).fetchone()["n"]
        return {"count": len(data), "total": total, "results": data}
    finally:
        conn.close()


@router.get("/messages/{message_id}")
def get_message(message_id: str) -> dict:
    """Full body for the preview pane."""
    conn = connect()
    try:
        m = conn.execute(
            """SELECT m.*, b.name AS business_name, c.full_name AS contact_name
               FROM messages m
               LEFT JOIN businesses b ON b.id = m.business_id
               LEFT JOIN contacts c ON c.id = m.contact_id
               WHERE m.id = ?""", (message_id,),
        ).fetchone()
        if not m:
            raise HTTPException(404, "message not found")
        return dict(m)
    finally:
        conn.close()


# A reply with no intent is not "unknown intent" - it is a message the classifier
# has not touched. Grouping it under 'unclassified' keeps that difference visible
# in the filter bar instead of silently folding it into the classifier's output.
_INTENT_KEY = "COALESCE(NULLIF(m.intent, ''), 'unclassified')"


@router.get("/inbox")
def inbox(workspace_id: str, intent: str | None = None, unread: bool = False,
          limit: int = 100) -> dict:
    """Replies, newest first, with the counts the filter bar needs.

    The Outbox can technically filter `direction=inbound`, but a reply is not a
    sent message: it has a different clock (when it arrived, not when we made it),
    a classification, and a read state. Folding those into the outbox would mean
    every consumer of a sent-message list also has to remember to exclude
    replies. This view is scoped to inbound for that reason, and it returns its
    own facet counts so the chips and the unread badge always agree with the
    list even when `limit` truncates it.
    """
    limit = max(1, min(limit, 200))
    conn = connect()
    try:
        facets = rows(conn.execute(
            f"""SELECT {_INTENT_KEY} AS intent, COUNT(*) AS n,
                       SUM(CASE WHEN m.read_at IS NULL THEN 1 ELSE 0 END) AS unread
                FROM messages m
                WHERE m.workspace_id = ? AND m.direction = 'inbound'
                GROUP BY 1 ORDER BY n DESC, intent""",
            (workspace_id,),
        ))
        where = ["m.workspace_id = ?", "m.direction = 'inbound'"]
        args: list = [workspace_id]
        if intent:
            where.append(f"{_INTENT_KEY} = ?")
            args.append(intent)
        if unread:
            where.append("m.read_at IS NULL")
        data = rows(conn.execute(
            f"""SELECT m.id, m.subject, m.from_email, m.to_email, m.intent,
                       m.thread_key, m.received_at, m.created_at, m.read_at,
                       substr(COALESCE(m.body, ''), 1, 160) AS preview,
                       b.name AS business_name, b.city AS business_city,
                       b.state AS business_state, c.full_name AS contact_name,
                       c.email AS contact_email
                FROM messages m
                LEFT JOIN businesses b ON b.id = m.business_id
                LEFT JOIN contacts c ON c.id = m.contact_id
                WHERE {' AND '.join(where)}
                ORDER BY COALESCE(m.received_at, m.created_at) DESC, m.created_at DESC
                LIMIT ?""",
            (*args, limit),
        ))
        return {
            "count": len(data),
            "total": sum(f["n"] for f in facets),
            "unread": sum(int(f["unread"] or 0) for f in facets),
            "intents": facets,
            "results": data,
        }
    finally:
        conn.close()


def _reply_parent(conn, msg: dict) -> dict | None:
    """The outbound message this reply answers, when we can actually prove it.

    Mailgun hands us `In-Reply-To`, and outbound rows store the Mailgun id in
    `provider_id`; both may carry angle brackets, so compare on the bare id. The
    thread fallback exists because provider ids are absent on dry-run rows and on
    mail imported before the pool rewrite - a wrong "no original found" is
    cheaper than showing a reply next to an unrelated send, so the fallback only
    considers outbound rows in the same thread that predate the reply.
    """
    replied = (msg.get("in_reply_to") or "").strip().strip("<>").strip()
    if replied:
        parent = conn.execute(
            """SELECT id, subject, body, from_email, to_email, step_order,
                      provider_status, sent_at, created_at
               FROM messages
               WHERE workspace_id = ? AND direction = 'outbound'
                 AND provider_id IS NOT NULL
                 AND REPLACE(REPLACE(provider_id, '<', ''), '>', '') = ?
               ORDER BY created_at DESC LIMIT 1""",
            (msg["workspace_id"], replied),
        ).fetchone()
        if parent:
            return dict(parent)
    key = (msg.get("thread_key") or "").strip()
    if not key:
        return None
    parent = conn.execute(
        """SELECT id, subject, body, from_email, to_email, step_order,
                  provider_status, sent_at, created_at
           FROM messages
           WHERE workspace_id = ? AND direction = 'outbound' AND thread_key = ?
             AND COALESCE(sent_at, created_at) <= ?
           ORDER BY COALESCE(sent_at, created_at) DESC LIMIT 1""",
        (msg["workspace_id"], key, msg.get("received_at") or msg.get("created_at") or ""),
    ).fetchone()
    return dict(parent) if parent else None


@router.get("/inbox/{message_id}")
def inbox_message(message_id: str) -> dict:
    """One reply: full body, who it is from, and the message it answered."""
    conn = connect()
    try:
        m = conn.execute(
            """SELECT m.*, b.name AS business_name, b.city AS business_city,
                      b.state AS business_state, b.phone AS business_phone,
                      c.full_name AS contact_name, c.title AS contact_title,
                      c.email AS contact_email, c.phone AS contact_phone
               FROM messages m
               LEFT JOIN businesses b ON b.id = m.business_id
               LEFT JOIN contacts c ON c.id = m.contact_id
               WHERE m.id = ? AND m.direction = 'inbound'""",
            (message_id,),
        ).fetchone()
        if not m:
            raise HTTPException(404, "inbound message not found")
        msg = dict(m)
        msg["parent"] = _reply_parent(conn, msg)
        msg["thread"] = _thread(conn, msg)
        return msg
    finally:
        conn.close()


@router.post("/inbox/{message_id}/read")
def mark_inbox_read(message_id: str) -> dict:
    """Remember that a human opened this reply. Idempotent by construction.

    `COALESCE` keeps the FIRST read: re-opening a reply must not move the
    timestamp forward, or "when was this read" answers a different question
    every time someone clicks it. Only inbound rows are addressable - marking a
    sent message read would be meaningless and is rejected rather than ignored.
    """
    conn = connect()
    try:
        cur = conn.execute(
            """UPDATE messages SET read_at = COALESCE(read_at, ?)
               WHERE id = ? AND direction = 'inbound'""",
            (utcnow(), message_id),
        )
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(404, "inbound message not found")
        row = conn.execute(
            "SELECT id, read_at FROM messages WHERE id = ?", (message_id,),
        ).fetchone()
        return dict(row)
    finally:
        conn.close()


# --------------------------------------------------------------------------
# Replying in thread
# --------------------------------------------------------------------------

class ReplyIn(BaseModel):
    """The one thing an operator types: the reply, plus an optional subject."""

    body: str
    subject: str | None = None


def _own_message_id(msg: dict) -> str:
    """This message's own Message-Id, bracketed, from what the webhook stored.

    `provider_id` on an inbound row is the `Message-Id` header the sender used.
    It is the only handle a reply can point `In-Reply-To` at, which is why the
    webhook writes it: a reply that does not name the message it answers is a
    brand new mail to the recipient, even if it looks like a thread to us.
    """
    raw = str(msg.get("provider_id") or "").strip().strip("<>").strip()
    return f"<{raw}>" if "@" in raw else ""


def _reply_headers(msg: dict) -> dict[str, str]:
    """`In-Reply-To` / `References` for a reply to `msg`, from stored headers.

    `in_reply_to` is the id the inbound message answered (the mail we sent) and
    `provider_id` is its own id, so the chain reads oldest-first the way mail
    clients walk it: "<our message> <their reply>". Nothing is invented: a row
    with neither header gets no threading headers rather than a fabricated id
    that would attach the reply to a conversation that does not exist.
    """
    own = _own_message_id(msg)
    prior = str(msg.get("in_reply_to") or "").strip().strip("<>").strip()
    chain: list[str] = []
    if "@" in prior:
        chain.append(f"<{prior}>")
    if own:
        chain.append(own)
    if not chain:
        return {}
    return {"In-Reply-To": own or chain[-1], "References": " ".join(chain)}


def _thread(conn, msg: dict, limit: int = 50) -> list[dict]:
    """Every message sharing this reply's `thread_key`, oldest first."""
    key = str(msg.get("thread_key") or "").strip()
    if not key:
        return []
    return rows(conn.execute(
        """SELECT id, direction, from_email, to_email, subject, body, intent,
                  provider_status, in_reply_to, received_at, sent_at, created_at
           FROM messages
           WHERE workspace_id = ? AND thread_key = ?
           ORDER BY COALESCE(received_at, sent_at, created_at) ASC, created_at ASC
           LIMIT ?""",
        (msg["workspace_id"], key, limit),
    ))


@router.post("/messages/{message_id}/reply")
def reply_in_thread(message_id: str, payload: ReplyIn) -> dict:
    """Answer an inbound message from the dashboard, in the thread it came from.

    The reply has to leave through the same code as a campaign send, or the
    inbox becomes a second write path that quietly skips suppression, the daily
    cap and the sending-domain bookkeeping the campaigns path maintains. So the
    order here is the campaign runner's: pick the domain, ask `check_send`, hand
    the verdict's send to `mailer.send`, then record the row.

    Two deliberate differences from a campaign send:

    - The mail leaves from the mailbox the person wrote to. Routing a reply
      through the pool would change the From: mid-conversation and burn the
      trust the thread has already earned.
    - The address is mailable by construction: their message reached this
      inbox, which is stronger evidence than a verifier. Suppression, role
      mailboxes and both caps still apply.
    """
    body = (payload.body or "").strip()
    if not body:
        raise HTTPException(400, "reply body is empty")

    settings = get_settings()
    conn = connect()
    try:
        src = conn.execute(
            "SELECT * FROM messages WHERE id = ? AND direction = 'inbound'",
            (message_id,),
        ).fetchone()
        if not src:
            raise HTTPException(404, "inbound message not found")
        msg = dict(src)

        ws_row = conn.execute(
            "SELECT * FROM workspaces WHERE id = ?", (msg["workspace_id"],),
        ).fetchone()
        if not ws_row:
            raise HTTPException(404, "workspace not found")
        ws = dict(ws_row)

        contact = None
        if msg.get("contact_id"):
            contact = conn.execute(
                "SELECT * FROM contacts WHERE id = ?", (msg["contact_id"],),
            ).fetchone()
        to_email = (
            (contact["email"] if contact else "")
            or msg.get("from_email")
            or ""
        ).strip()
        if "@" not in to_email:
            raise HTTPException(409, "no_email: the reply has no address to answer")

        from_email = (msg.get("to_email") or "").strip() or settings.mailgun_sender
        from_name = ws.get("name") or ""

        mid = new_id()
        route = mailer.choose_domain(mid, sender=from_email)
        if route["from_email"] and route["from_email"] != from_email:
            # The pool wanted to move the domain. A reply that leaves from a
            # different domain than the one written to is a different sender
            # answering under the same name, so refuse and say which is which.
            raise HTTPException(
                409,
                f"domain_not_configured: cannot reply as {from_email}; "
                f"the pool would send it from {route['from_email']}",
            )

        domain = compliance.domain_of(from_email)
        status = ""
        disabled_reason = ""
        if domain:
            rule = conn.execute(
                "SELECT status, disabled_reason FROM sending_domains"
                " WHERE lower(domain) = lower(?)",
                (domain,),
            ).fetchone()
            if rule:
                status = str(rule["status"] or "").strip().lower()
                disabled_reason = str(rule["disabled_reason"] or "").strip()
        if status and status != "enabled":
            detail = f"sending domain {domain} is {status}"
            if disabled_reason:
                detail += f" ({disabled_reason})"
            raise HTTPException(409, f"domain_disabled: {detail}")

        verdict = compliance.check_send(
            ws["id"], to_email, "verified", from_email, ws["daily_send_cap"],
        )
        if not verdict:
            # `check_send` owns the vocabulary: suppression, role mailbox, the
            # per-address cap and the per-domain cap all arrive as reason codes.
            raise HTTPException(409, f"{verdict.reason}: {verdict.detail}")

        token = compliance.unsubscribe_token(msg["workspace_id"], to_email)
        # A reply is the warmest moment there is: carry the booking link as text
        # so the prospect can pick a time instead of waiting on us to follow up.
        sent_body = ai.ensure_booking(body) + compliance.footer(ws, token)
        raw_subject = (payload.subject or "").strip() or str(msg.get("subject") or "")
        subject = raw_subject
        if subject and not subject.lower().startswith("re:"):
            subject = f"Re: {subject}"
        elif not subject:
            subject = "Re: your message"

        headers = mailer.build_unsub_headers(
            f"{settings.public_base_url}/u/{token}"
        )
        headers.update(_reply_headers(msg))

        sent = mailer.send(
            from_email, from_name, to_email, subject, sent_body,
            headers=headers, message_id=mid,
            include_booking=True,
        )

        now = utcnow()
        conn.execute(
            """INSERT INTO messages (id,workspace_id,contact_id,business_id,direction,
               from_email,to_email,subject,body,provider_id,provider_status,in_reply_to,
               thread_key,sending_domain,sending_note,sent_at,created_at)
               VALUES (?,?,?,?,'outbound',?,?,?,?,?,?,?,?,?,?,?,?)""",
            (mid, msg["workspace_id"], msg.get("contact_id"), msg.get("business_id"),
             from_email, to_email, subject, sent_body,
             sent.get("provider_id"), sent.get("status"),
             _own_message_id(msg) or None,
             msg.get("thread_key"), sent.get("domain") or route["domain"],
             sent.get("pool_note") or route["note"], now, now),
        )
        conn.commit()

        if not sent.get("ok"):
            # The row is kept on purpose: a reply that never left is something
            # the operator has to see, not a 500 that leaves no trace.
            raise HTTPException(502, f"send failed: {sent.get('detail')}")

        saved = conn.execute(
            "SELECT * FROM messages WHERE id = ?", (mid,),
        ).fetchone()
        return {
            "ok": True,
            "message": dict(saved),
            "thread": _thread(conn, msg),
        }
    finally:
        conn.close()
