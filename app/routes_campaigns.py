"""Sequences, enrollment, and the send worker.

The worker is deliberately a pull-based tick (`POST /api/worker/tick`) rather
than a background thread: it is trivially testable, it is safe under multiple
replicas, and it makes "why did that email go out" answerable.
"""
from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from . import ai, compliance, mailer, schedule
from .config import get_settings
from .db import connect, new_id, rows, utcnow

router = APIRouter(prefix="/api", tags=["campaigns"])


class StepIn(BaseModel):
    step_order: int
    channel: str = "email"
    delay_days: int = 0
    subject_template: str | None = None
    body_template: str | None = None
    variant_of: str | None = None
    # Relative share of the A/B split for this step. NULL = 1, i.e. even split.
    variant_weight: int | None = None


class SequenceIn(BaseModel):
    workspace_id: str
    name: str
    steps: list[StepIn]
    send_window: str = "weekdays_9_16"
    stop_on_reply: bool = True


@router.post("/sequences")
def create_sequence(body: SequenceIn) -> dict:
    conn = connect()
    try:
        sid = new_id()
        conn.execute(
            """INSERT INTO sequences (id,workspace_id,name,status,send_window,stop_on_reply,created_at)
               VALUES (?,?,?,'draft',?,?,?)""",
            (sid, body.workspace_id, body.name, body.send_window, int(body.stop_on_reply), utcnow()),
        )
        for s in body.steps:
            conn.execute(
                """INSERT INTO sequence_steps (id,sequence_id,step_order,channel,delay_days,
                   subject_template,body_template,variant_of,variant_weight,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (new_id(), sid, s.step_order, s.channel, s.delay_days,
                 s.subject_template, s.body_template, s.variant_of,
                 s.variant_weight, utcnow()),
            )
        conn.commit()
        return {"id": sid, "name": body.name, "steps": len(body.steps), "status": "draft"}
    finally:
        conn.close()


@router.post("/sequences/{sequence_id}/activate")
def activate(sequence_id: str) -> dict:
    conn = connect()
    try:
        if not conn.execute("SELECT 1 FROM sequences WHERE id = ?", (sequence_id,)).fetchone():
            raise HTTPException(404, "sequence not found")
        conn.execute("UPDATE sequences SET status = 'active' WHERE id = ?", (sequence_id,))
        conn.commit()
        return {"id": sequence_id, "status": "active"}
    finally:
        conn.close()


class EnrollIn(BaseModel):
    business_ids: list[str]
    skip_blocked: bool = True
    # Optional. Normally inferred from the research that produced the lead.
    client_business_id: str | None = None


def _client_for_lead(conn, business_id: str, seq_client: str | None) -> str | None:
    """Which client's voice does this lead belong to?

    A business can be researched for more than one client (the same garage
    would buy SEO from an agency and doors from a supplier). The research row
    is the only place that records which client a lead was found *for*, so it
    is the source of truth — taking "the most recent row" instead would let
    client B's campaign send the note client A wrote.
    """
    if seq_client:
        return seq_client
    row = conn.execute(
        "SELECT client_business_id FROM research_leads"
        " WHERE business_id = ? AND client_business_id IS NOT NULL"
        " ORDER BY created_at DESC LIMIT 1",
        (business_id,),
    ).fetchone()
    return row["client_business_id"] if row else None


@router.post("/sequences/{sequence_id}/enroll")
def enroll(sequence_id: str, body: EnrollIn) -> dict:
    conn = connect()
    try:
        seq = conn.execute("SELECT * FROM sequences WHERE id = ?", (sequence_id,)).fetchone()
        if not seq:
            raise HTTPException(404, "sequence not found")
        seq_client = (seq["client_business_id"] if "client_business_id" in seq.keys() else None)
        enrolled, skipped = [], []
        for bid in body.business_ids:
            contact = conn.execute(
                "SELECT * FROM contacts WHERE business_id = ? ORDER BY is_primary DESC LIMIT 1", (bid,)
            ).fetchone()
            if not contact:
                skipped.append({"business_id": bid, "reason": "no_contact"})
                continue
            verdict = compliance.check_send(
                seq["workspace_id"], contact["email"], contact["email_status"],
                get_settings().mailgun_sender, 10**6, enforce_domain_cap=False,
            )
            if not verdict and body.skip_blocked:
                skipped.append({"business_id": bid, "reason": verdict.reason})
                continue
            # A researched lead can carry the agent's own first touch, written for
            # this company about the signal we actually found. Enrolling it uses
            # that instead of the sequence's generic step 1.
            client_id = body.client_business_id or _client_for_lead(conn, bid, seq_client)
            rl = conn.execute(
                "SELECT email_subject, email_body FROM research_leads"
                " WHERE business_id = ? AND COALESCE(email_subject, '') != ''"
                " AND (client_business_id = ? OR ? IS NULL)"
                " ORDER BY created_at DESC LIMIT 1",
                (bid, client_id, client_id),
            ).fetchone()
            conn.execute(
                """INSERT INTO enrollments (id,sequence_id,business_id,contact_id,status,current_step,
                   next_send_at,created_at,override_subject,override_body,client_business_id)
                   VALUES (?,?,?,?,'active',0,?,?,?,?,?)
                   ON CONFLICT (sequence_id, business_id) DO NOTHING""",
                (new_id(), sequence_id, bid, contact["id"], utcnow(), utcnow(),
                 rl["email_subject"] if rl else None, rl["email_body"] if rl else None,
                 client_id),
            )
            enrolled.append(bid)
        conn.commit()
        return {"enrolled": len(enrolled), "skipped": skipped}
    finally:
        conn.close()


def render(template: str, ctx: dict) -> str:
    def sub(m: re.Match) -> str:
        key = m.group(1).strip()
        return str(ctx.get(key, ""))
    return re.sub(r"\{\{\s*([a-z_]+)\s*\}\}", sub, template or "")


def _client_voice(client, fallback: dict | None) -> dict:
    """The client's own voice, built from the research we already cached.

    A follow-up step written with {{ai_snippet}} is filled at send time from the
    *workspace* profile by default. In client mode that would slide a pitch for
    our services into an email the client signed. The cached site research is
    the only description of the client we actually have, so use it.
    """
    voice = dict(fallback or {})
    try:
        stored = client["site_research"] if "site_research" in client.keys() else None
        data = json.loads(stored) if isinstance(stored, str) and stored.strip() else (stored or {})
    except Exception:  # noqa: BLE001 - bad cache must not stop a send
        data = {}
    if not isinstance(data, dict):
        data = {}
    return ai.voice_from_research(data, voice)


def _client_reply_to(conn, client_id: str) -> str:
    """A verified address that belongs to the client, or ''.

    Replies have to reach the client, or the client never sees the lead answer
    and the whole exercise is pointless. We only use an address that was
    published on their own site and passed verification — nothing invented.
    """
    row = conn.execute(
        "SELECT email FROM contacts WHERE business_id = ?"
        " AND email_status IN ('valid', 'verified') ORDER BY is_primary DESC LIMIT 1",
        (client_id,),
    ).fetchone()
    return (row["email"] if row else "") or ""


@router.post("/worker/tick")
def tick(workspace_id: str, limit: int = 25) -> dict:
    """Send every message that is due. Returns a per-recipient audit trail."""
    conn = connect()
    results: list[dict] = []
    settings = get_settings()
    run_id = uuid.uuid4().hex[:12]
    # A claim older than this is from a worker that died mid-send.
    claim_stale = (datetime.now(timezone.utc) - timedelta(minutes=15)).isoformat()
    try:
        ws = conn.execute("SELECT * FROM workspaces WHERE id = ?", (workspace_id,)).fetchone()
        if not ws:
            raise HTTPException(404, "workspace not found")
        profile = conn.execute(
            "SELECT * FROM ai_profiles WHERE workspace_id = ? ORDER BY created_at LIMIT 1", (workspace_id,)
        ).fetchone()

        due = rows(conn.execute(
            """SELECT e.*, s.stop_on_reply, s.send_window, s.name AS seq_name,
                      s.reply_to AS seq_reply_to, s.from_email AS seq_from_email
               FROM enrollments e
               JOIN sequences s ON s.id = e.sequence_id
               WHERE s.workspace_id = ? AND e.status = 'active'
                 AND (e.next_send_at IS NULL OR e.next_send_at <= ?)
               LIMIT ?""",
            (workspace_id, utcnow(), limit),
        ))

        for en in due:
            # Claim before doing any work: a manual tick and a timer tick can
            # overlap, and double-sending one prospect burns the whole domain.
            claimed = conn.execute(
                """UPDATE enrollments SET claimed_at = ?, claimed_by = ?
                   WHERE id = ? AND (claimed_at IS NULL OR claimed_at < ?)""",
                (utcnow(), run_id, en["id"], claim_stale),
            ).rowcount
            conn.commit()
            if not claimed:
                continue
            step = schedule.choose_step(
                conn, en["id"], en["sequence_id"], en["current_step"] + 1
            )
            if not step:
                conn.execute("UPDATE enrollments SET status='finished' WHERE id=?", (en["id"],))
                results.append({"enrollment": en["id"], "status": "finished"})
                conn.commit()
                continue
            # Stamp the A/B arm (or NULL when this family has no variants) so
            # per-variant reply rates are reconstructable from the message log.
            variant_step_id = schedule.variant_for_send(conn, en["id"], step)
            if step["channel"] != "email":
                # Non-email steps are worked by a human, so they have to become a task row
                # or nobody ever sees them: the dashboard's "Open tasks" tile reads this
                # table, and before this insert nothing in the codebase wrote to it, so the
                # tile could not leave zero and the task queue was permanently empty.
                #
                # This branch sits before the send-window check on purpose. The window
                # exists so we do not email a stranger at 2am; a call or LinkedIn task is
                # ours to do and must be created when it falls due, not deferred to 9am.
                next_at = (datetime.now(timezone.utc) + timedelta(days=step["delay_days"])).isoformat()
                conn.execute(
                    """INSERT INTO tasks (id, workspace_id, enrollment_id, business_id, contact_id,
                                          kind, due_at, notes, status, created_at)
                       SELECT ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?
                       WHERE NOT EXISTS (
                           SELECT 1 FROM tasks
                           WHERE enrollment_id = ? AND kind = ? AND status = 'open'
                       )""",
                    (new_id(), ws["id"], en["id"], en["business_id"], en["contact_id"],
                     step["channel"], next_at,
                     f"{step['channel']} step {step['step_order']} of {en['seq_name']}",
                     utcnow(), en["id"], step["channel"]),
                )
                conn.execute(
                    """UPDATE enrollments SET current_step = current_step + 1, next_send_at = ?,
                       claimed_at = NULL, claimed_by = NULL WHERE id = ?""",
                    (next_at, en["id"]),
                )
                conn.commit()
                results.append({"enrollment": en["id"], "status": "task_only", "channel": step["channel"]})
                continue
            if not schedule.is_open(en["send_window"], settings.send_tz):
                # Leave next_send_at untouched so it goes out when the window opens
                # instead of being silently dropped - and drop the claim, or the next
                # tick inside the 15-minute claim window would skip this row entirely.
                conn.execute(
                    "UPDATE enrollments SET claimed_at = NULL, claimed_by = NULL WHERE id = ?",
                    (en["id"],),
                )
                conn.commit()
                results.append({"enrollment": en["id"], "status": "outside_send_window",
                                "window": en["send_window"]})
                continue

            contact = conn.execute("SELECT * FROM contacts WHERE id = ?", (en["contact_id"],)).fetchone()
            biz = conn.execute("SELECT * FROM businesses WHERE id = ?", (en["business_id"],)).fetchone()
            if not contact or not biz:
                conn.execute("UPDATE enrollments SET status='stopped', stopped_reason='missing_data' WHERE id=?", (en["id"],))
                results.append({"enrollment": en["id"], "status": "stopped", "reason": "missing_data"})
                continue

            from_email = settings.mailgun_sender
            from_name = settings.mailgun_sender_name or ws["name"]
            reply_to = settings.mailgun_reply_to or from_email
            # Who is speaking? A lead researched for a client is mailed *as*
            # that client: their name on the envelope, replies routed to them,
            # and a footer identifying them as the sender. Skipping this sends
            # an email signed as the researched company from our own domain —
            # the exact inversion of the direction the research runs in.
            client = None
            client_id = en["client_business_id"] if "client_business_id" in en.keys() else None
            if client_id:
                client = conn.execute("SELECT * FROM businesses WHERE id = ?", (client_id,)).fetchone()
            if client:
                from_name = client["name"]
                explicit_from = (en["seq_from_email"] or "").strip() if "seq_from_email" in en.keys() else ""
                from_email = explicit_from or from_email
                reply_to = (
                    (en["seq_reply_to"] or "").strip() if "seq_reply_to" in en.keys() else ""
                ) or _client_reply_to(conn, client["id"]) or reply_to
            # Choose the sending domain before compliance, not inside mailer.send:
            # the daily cap is counted per from-address, so counting the message
            # against a domain it will not leave on would let the cap be bypassed
            # by a pool. The id is the message row's own id, so a retry of this
            # exact send lands on the same domain.
            mid = new_id()
            route = mailer.choose_domain(mid, sender=from_email)
            from_email = route["from_email"] or from_email
            verdict = compliance.check_send(
                workspace_id, contact["email"], contact["email_status"], from_email, ws["daily_send_cap"]
            )
            if not verdict:
                conn.execute(
                    "UPDATE enrollments SET status='stopped', stopped_reason=? WHERE id=?",
                    (verdict.reason, en["id"]),
                )
                results.append({"enrollment": en["id"], "status": "blocked", "reason": verdict.reason,
                                "detail": verdict.detail})
                continue

            ctx = {
                "business_name": biz["name"],
                "city": biz["city"],
                "state": biz["state"],
                "category": biz["category"],
                "contact_first_name": (contact["full_name"] or "there").split(" ")[0],
                "booking_url": ai.booking_url(),
            }
            body_tpl = step["body_template"] or ""
            snippet_text = None
            if "{{ai_snippet}}" in body_tpl:
                # Cite the prospect's own website when we have researched it.
                # This is the difference between "you're a roofer in Columbus"
                # and something a human can tell was written for them, and it
                # costs nothing at send time because the profile is cached.
                observed = ""
                try:
                    from . import research as _research

                    stored = biz["site_research"] if "site_research" in biz.keys() else None
                    observed = _research.brief(stored)
                except Exception:  # noqa: BLE001 - a bad cache must never stop a send
                    observed = ""
                gen = ai.generate_snippet(
                    _client_voice(client, dict(profile) if profile else {}) if client else
                    (dict(profile) if profile else {}),
                    dict(biz), dict(contact), detail=observed
                )
                snippet_text = gen["text"]
                body_tpl = body_tpl.replace("{{ai_snippet}}", snippet_text)

            # A template may close with {{booking_url}}. Fill it here, or drop the
            # line with a logged warning when no link is configured, so a step
            # never ships a booking label with nowhere to click.
            body_tpl = ai.resolve_booking(body_tpl)
            body = render(body_tpl, ctx)
            subject = render(step["subject_template"] or "", ctx)

            # Step 1 for a researched lead: the agent already wrote this email for
            # this exact company about the signal we found. Replaying the generic
            # template over it would throw away the only reason we researched them.
            override = conn.execute(
                "SELECT override_subject, override_body FROM enrollments WHERE id = ?", (en["id"],)
            ).fetchone()
            if override and step["step_order"] == 1:
                if (override["override_subject"] or "").strip():
                    subject = render(override["override_subject"].strip(), ctx)
                if (override["override_body"] or "").strip():
                    # Rendered, not pasted: a client's first-touch template keeps
                    # {{business_name}}/{{city}} so one note can serve every lead.
                    body = render(ai.resolve_booking(override["override_body"].strip()), ctx)
                    snippet_text = snippet_text or "lead-research"

            # The link goes in as plain text ahead of the compliance footer: an
            # anchor can be stripped by a client, a bare URL cannot.
            body = ai.ensure_booking(body)

            token = compliance.unsubscribe_token(workspace_id, contact["email"])
            if client:
                # The client is the sender, so the client is who the footer
                # has to identify. Their address comes from research; when we
                # do not have one we use ours and say on the message that it
                # was sent on their behalf, rather than leaving the reader
                # unable to tell who is actually emailing them.
                addr = compliance.address_line(dict(client)) or ws["physical_address"]
                body += compliance.footer_for(client["name"], addr, token, operator=ws["name"])
            else:
                body += compliance.footer(dict(ws), token)

            unsub_url = f"{settings.public_base_url}/u/{token}"
            sent = mailer.send(
                from_email, from_name, contact["email"], subject, body,
                reply_to=reply_to,
                headers=mailer.build_unsub_headers(unsub_url),
                message_id=mid,
                include_booking=True,
            )

            conn.execute(
                """INSERT INTO messages (id,workspace_id,enrollment_id,contact_id,business_id,direction,
                   step_order,from_email,to_email,subject,body,provider_id,provider_status,snippet_text,
                   variant_step_id,sending_domain,sending_note,thread_key,sent_at,created_at)
                   VALUES (?,?,?,?,?,'outbound',?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (mid, workspace_id, en["id"], contact["id"], biz["id"], step["step_order"], from_email,
                 contact["email"], subject, body, sent["provider_id"], sent["status"], snippet_text,
                 variant_step_id,
                 sent.get("domain") or route["domain"], route["note"],
                 f"c:{contact['id']}", utcnow(), utcnow()),
            )
            if not sent["ok"]:
                conn.execute(
                    "UPDATE enrollments SET status='stopped', stopped_reason='send_failed' WHERE id=?",
                    (en["id"],),
                )
                results.append({"enrollment": en["id"], "status": "send_failed", "detail": sent["detail"]})
            else:
                nxt = conn.execute(
                    """SELECT delay_days FROM sequence_steps WHERE sequence_id = ? AND step_order > ?
                       AND variant_of IS NULL ORDER BY step_order LIMIT 1""",
                    (en["sequence_id"], step["step_order"]),
                ).fetchone()
                next_at = None
                if nxt:
                    next_at = (datetime.now(timezone.utc) + timedelta(days=nxt["delay_days"])).isoformat()
                conn.execute(
                    """UPDATE enrollments SET current_step = ?, next_send_at = ?,
                       claimed_at = NULL, claimed_by = NULL WHERE id = ?""",
                    (step["step_order"], next_at, en["id"]),
                )
                if next_at is None:
                    conn.execute("UPDATE enrollments SET status='finished' WHERE id=?", (en["id"],))
                results.append({"enrollment": en["id"], "status": "sent", "to": contact["email"],
                                "subject": subject, "provider_id": sent["provider_id"],
                                # Enough to answer "who did this come from?" without
                                # going back to the database after the fact.
                                "from": f"{from_name} <{from_email}>",
                                "reply_to": reply_to, "as_client": bool(client),
                                "domain": sent.get("domain") or route["domain"],
                                "next_send_at": next_at})
            conn.commit()
        return {"processed": len(results), "results": results}
    finally:
        conn.close()


class TaskPatch(BaseModel):
    status: str = "done"


@router.get("/tasks")
def list_tasks(workspace_id: str, status: str = "open", limit: int = 200) -> dict:
    """The task queue: steps with a non-email channel that a human has to work."""
    conn = connect()
    try:
        queue = rows(conn.execute(
            """SELECT t.*, b.name AS business_name, c.email AS to_email
               FROM tasks t
               LEFT JOIN businesses b ON b.id = t.business_id
               LEFT JOIN contacts c ON c.id = t.contact_id
               WHERE t.workspace_id = ? AND (? = '' OR t.status = ?)
               ORDER BY COALESCE(t.due_at, t.created_at) LIMIT ?""",
            (workspace_id, status, status, limit),
        ))
    finally:
        conn.close()
    return {"results": queue, "count": len(queue)}


@router.patch("/tasks/{task_id}")
def update_task(task_id: str, body: TaskPatch) -> dict:
    """Close a task. Without this the queue only ever grows and the tile is noise."""
    if body.status not in ("open", "done", "skipped"):
        raise HTTPException(422, "status must be open, done or skipped")
    conn = connect()
    try:
        exists = conn.execute("SELECT id FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not exists:
            raise HTTPException(404, "task not found")
        conn.execute(
            "UPDATE tasks SET status = ?, completed_at = ? WHERE id = ?",
            (body.status, None if body.status == "open" else utcnow(), task_id),
        )
        conn.commit()
    finally:
        conn.close()
    return {"id": task_id, "status": body.status}


@router.get("/sequences/{sequence_id}/stats")
def stats(sequence_id: str) -> dict:
    conn = connect()
    try:
        s = rows(conn.execute(
            """SELECT status, COUNT(*) AS n FROM enrollments WHERE sequence_id = ? GROUP BY status""",
            (sequence_id,),
        ))
        sent = conn.execute(
            """SELECT COUNT(*) AS n FROM messages m JOIN enrollments e ON e.id = m.enrollment_id
               WHERE e.sequence_id = ? AND m.direction = 'outbound'""", (sequence_id,),
        ).fetchone()
        replies = conn.execute(
            """SELECT COUNT(*) AS n FROM messages m JOIN enrollments e ON e.id = m.enrollment_id
               WHERE e.sequence_id = ? AND m.direction = 'inbound'""", (sequence_id,),
        ).fetchone()
        return {"enrollment_status": {r["status"]: r["n"] for r in s},
                "sent": sent["n"], "replies": replies["n"]}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Per-variant performance (LR-15)
#
# A total cannot be compared with anything, so every number below is computed
# from the arm it belongs to: a variant's reply rate is that variant's replies
# over *that variant's* sends. Anything else is a campaign number wearing a
# variant's name.
# ---------------------------------------------------------------------------

# Mirrors deliverability.HARD_FAILURE_SEVERITIES: only a permanent failure is a
# bounce. A 4xx is the receiver asking us to come back later.
_HARD_FAILURE_SEVERITIES = {"permanent"}

# A provider that refused the handoff never reached an inbox, so it can neither
# be replied to nor bounce. Those rows stay out of the denominator; everything
# else (including a dry run, which is a real render and a real routing decision)
# counts as a send.
_NOT_SENT_STATUSES = ("failed", "unconfigured")


def _rate(numerator: int, denominator: int) -> float | None:
    """A rate computed from its own denominator, or None when there is none.

    None rather than 0.0: an arm with no sends has no reply rate, and reporting
    "0%" would read as "this variant failed" instead of "there is no data".
    """
    if denominator <= 0:
        return None
    return round(numerator / denominator, 4)


def _subject_label(subject: str | None) -> str | None:
    """The variant's subject, collapsed to one line so two arms can be told apart."""
    text = " ".join(str(subject or "").split())
    return text[:80] or None


@router.get("/sequences/{sequence_id}/variants")
def variant_performance(sequence_id: str, min_sample: int | None = Query(default=None, ge=1)) -> dict:
    """Per-arm sent / replies / reply_rate / bounces for one sequence.

    Attribution rules, because they decide whether the comparison means anything:

      * sent — outbound message rows carrying a `variant_step_id`, minus the ones
        the provider refused. The column exists precisely so an A/B arm is still
        known after the fact, including the control arm (which records its own
        step id).

      * replies — an inbound message has no `enrollment_id` (the webhook links it
        to a contact, not to a send), so a reply is matched to the send it
        answers: same contact, received at or after that send. One reply answers
        one send, hence COUNT(DISTINCT outbound), so a chatty lead cannot make a
        variant look better than it is.

      * bounces — hard bounces only, read from the stored provider event and
        joined on Message-Id, the same rule the deliverability guard uses.

    Ordering is by (step_order, control first, step id) and the rates are
    rounded, so the response diffs cleanly between runs. Arms below the floor are
    still reported with their real numbers, marked `sample_size: low`, and carry
    a warning: hiding a thin arm is how a losing variant quietly becomes the
    winner.
    """
    settings = get_settings()
    floor = int(min_sample or settings.variant_sample_floor)
    not_sent = ",".join("?" * len(_NOT_SENT_STATUSES))

    conn = connect()
    try:
        if not conn.execute("SELECT 1 FROM sequences WHERE id = ?", (sequence_id,)).fetchone():
            raise HTTPException(404, "sequence not found")

        steps = rows(conn.execute(
            """SELECT id, step_order, subject_template, variant_of, variant_weight
                 FROM sequence_steps WHERE sequence_id = ? ORDER BY step_order, id""",
            (sequence_id,),
        ))

        counts = {
            r["variant_id"]: r
            for r in rows(conn.execute(
                f"""SELECT m.variant_step_id AS variant_id,
                           COUNT(*) AS sent,
                           SUM(CASE WHEN EXISTS (
                                 SELECT 1 FROM messages r
                                  WHERE r.direction = 'inbound'
                                    AND r.contact_id = m.contact_id
                                    AND COALESCE(r.received_at, r.created_at)
                                        >= COALESCE(m.sent_at, m.created_at)
                               ) THEN 1 ELSE 0 END) AS replies
                      FROM messages m JOIN enrollments e ON e.id = m.enrollment_id
                     WHERE e.sequence_id = ? AND m.direction = 'outbound'
                       AND m.variant_step_id IS NOT NULL
                       AND COALESCE(m.provider_status, '') NOT IN ({not_sent})
                     GROUP BY m.variant_step_id""",
                (sequence_id, *_NOT_SENT_STATUSES),
            ))
        }

        bounced: dict[str, set[str]] = {}
        for ev in rows(conn.execute(
            """SELECT m.variant_step_id AS variant_id, m.id AS message_id, ev.payload AS payload
                 FROM messages m
                 JOIN enrollments e ON e.id = m.enrollment_id
                 JOIN events ev ON ev.message_id = m.provider_id
                WHERE e.sequence_id = ? AND m.direction = 'outbound'
                  AND m.variant_step_id IS NOT NULL AND ev.type = 'failed'""",
            (sequence_id,),
        )):
            try:
                payload = json.loads(ev["payload"] or "{}")
            except (TypeError, ValueError):
                payload = {}
            if str(payload.get("severity") or "").strip().lower() in _HARD_FAILURE_SEVERITIES:
                bounced.setdefault(ev["variant_id"], set()).add(ev["message_id"])

        # The arms that exist: every group of steps that shares a step_order and
        # actually splits (a sibling, or a step declared as a variant of another).
        # A step with no sibling is not an arm and has nothing to compare.
        groups: dict[int, list[dict]] = {}
        for st in steps:
            groups.setdefault(int(st["step_order"]), []).append(st)
        chosen: list[dict] = []
        for order in sorted(groups):
            group = groups[order]
            if len(group) > 1 or any(g["variant_of"] for g in group):
                chosen.extend(group)

        # A send can name an arm whose step row has since been edited away.
        # Report those under their own id instead of dropping real sends.
        known = {st["id"] for st in chosen}
        for variant_id in sorted(set(counts) - known):
            chosen.append({"id": variant_id, "step_order": None, "subject_template": None,
                           "variant_of": None, "variant_weight": None})

        def order_key(st: dict) -> tuple:
            return (
                st["step_order"] if st["step_order"] is not None else 10 ** 6,
                1 if st["variant_of"] else 0,   # control arm first
                st["id"],
            )

        variants = []
        for st in sorted(chosen, key=order_key):
            row = counts.get(st["id"])
            sent = int(row["sent"] or 0) if row else 0
            replies = int(row["replies"] or 0) if row else 0
            bounces = len(bounced.get(st["id"], ()))
            if sent == 0:
                sample, warning = "none", "no sends yet: rates are null, not zero"
            elif sent < floor:
                sample = "low"
                warning = (f"only {sent} sends, below the {floor}-send floor: "
                           "the rate is not evidence yet")
            else:
                sample, warning = "ok", None
            variants.append({
                "variant_step_id": st["id"],
                "step_order": st["step_order"],
                "arm": "variant" if st["variant_of"] else "control",
                "variant_of": st["variant_of"],
                "weight": int(st["variant_weight"] or 1),
                "subject": _subject_label(st["subject_template"]),
                "sent": sent,
                "replies": replies,
                "reply_rate": _rate(replies, sent),
                "bounces": bounces,
                "bounce_rate": _rate(bounces, sent),
                "sample_size": sample,
                "warning": warning,
            })

        return {"sequence_id": sequence_id, "min_sample": floor, "variants": variants}
    finally:
        conn.close()
