"""Send windows.

`send_window` is stored on the sequence but was previously decorative — mail
went out whenever the tick ran, including 3am local time, which is exactly the
pattern that gets a new sending domain throttled.

Spec format: `always` | `<days>_<start>_<end>` where days is `weekdays`,
`weekend`, `daily`, or `mon,tue,...`. Hours are 24h, inclusive of start and
exclusive of end, evaluated in the workspace timezone.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .config import get_settings
from .db import new_id, rows, utcnow

_DAY_ALIASES = {
    "daily": set(range(7)),
    "weekdays": {0, 1, 2, 3, 4},
    "weekend": {5, 6},
}
_NAMES = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


def _tz(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or "America/New_York")
    except Exception:  # noqa: BLE001 - bad tz must not stop the worker
        return ZoneInfo("America/New_York")


def parse(spec: str | None) -> tuple[set[int], int, int] | None:
    """Returns (days, start_hour, end_hour) or None for 'always'."""
    spec = (spec or "always").strip().lower()
    if spec in {"", "always", "any", "24x7"}:
        return None
    parts = spec.split("_")
    if len(parts) != 3:
        return None
    days_raw, start_raw, end_raw = parts
    if days_raw in _DAY_ALIASES:
        days = _DAY_ALIASES[days_raw]
    else:
        days = {_NAMES[d] for d in days_raw.split(",") if d in _NAMES}
        if not days:
            return None
    try:
        start, end = int(start_raw), int(end_raw)
    except ValueError:
        return None
    if not (0 <= start < 24 and 0 <= end <= 24) or start >= end:
        return None
    return days, start, end


def is_open(spec: str | None, tz_name: str | None, now: datetime | None = None) -> bool:
    window = parse(spec)
    if window is None:
        return True
    days, start, end = window
    local = (now or datetime.now(ZoneInfo("UTC"))).astimezone(_tz(tz_name))
    return local.weekday() in days and start <= local.hour < end


def next_open(spec: str | None, tz_name: str | None, now: datetime | None = None) -> datetime:
    """Next UTC instant the window opens (or now, if it is already open)."""
    window = parse(spec)
    base = (now or datetime.now(ZoneInfo("UTC"))).astimezone(_tz(tz_name))
    if window is None:
        return base.astimezone(ZoneInfo("UTC"))
    days, start, end = window

    candidate = base.replace(minute=0, second=0, microsecond=0)
    for _ in range(0, 15 * 24):  # two weeks is more than enough
        if candidate.weekday() in days and start <= candidate.hour < end:
            return max(candidate, base).astimezone(ZoneInfo("UTC"))
        candidate += timedelta(hours=1)
    return (base + timedelta(days=1)).astimezone(ZoneInfo("UTC"))


# --------------------------------------------------------------------- A/B
#
# `sequence_steps.variant_of` has existed since the first schema and nothing
# ever read it, so every enrollment got the control copy. Assignment lives
# here, next to the other send-time decisions, for one reason: it has to be
# deterministic and it has to be *persisted*. Hashing the enrollment id means
# two workers racing on the same row draw the same variant, a retry after a
# crash draws the same variant, and a lead never flips copy mid-sequence.
#
# The hash deliberately namespaces on the base step id as well as the
# enrollment: two A/B steps in one sequence should be independent draws, not
# the same 50% of leads getting B both times.

DEFAULT_VARIANT_WEIGHT = 1


def _step_weight(step) -> int:
    """Share of the split this step gets. NULL/absent means an even share."""
    keys = step.keys() if hasattr(step, "keys") else ()
    raw = step["variant_weight"] if "variant_weight" in keys else None
    if raw is None:
        return DEFAULT_VARIANT_WEIGHT
    try:
        return max(int(raw), 0)
    except (TypeError, ValueError):
        return DEFAULT_VARIANT_WEIGHT


def _is_active(step) -> bool:
    """False only when the row explicitly says the arm was retired.

    NULL is treated as live so a database written before LR-16 (where the column
    did not exist and the migration backfills nothing) keeps every arm in play.
    """
    keys = step.keys() if hasattr(step, "keys") else ()
    if "is_active" not in keys:
        return True
    raw = step["is_active"]
    return True if raw is None else bool(raw)


def _bucket(enrollment_id: str, base_step_id: str, span: int) -> int:
    """Stable point in [0, span) for this enrollment at this step.

    sha256 rather than hash(): Python's builtin hash is salted per process, so
    it would hand a lead a different variant after every worker restart.
    """
    digest = hashlib.sha256(f"{enrollment_id}\x00{base_step_id}".encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") % span


def pick_variant(enrollment_id: str, base_step_id: str, candidates: list):
    """Pick one candidate by weight, deterministically for this enrollment.

    `candidates` are step rows (or dicts) and include the control. With no
    weights configured every candidate gets 1, which is the even split A/B
    callers expect; weights are relative shares, so 1 and 3 is a 25/75 test.
    """
    if not candidates:
        return None
    weights = [_step_weight(step) for step in candidates]
    total = sum(weights)
    if total <= 0:
        # All shares zero would make the step unsendable; treat it as even.
        weights = [1] * len(candidates)
        total = len(candidates)
    point = _bucket(enrollment_id, base_step_id, total)
    for step, weight in zip(candidates, weights):
        if point < weight:
            return step
        point -= weight
    return candidates[-1]


def choose_step(conn, enrollment_id: str, sequence_id: str, step_order: int):
    """The step row this enrollment should send, applying the A/B split.

    Returns the control step unchanged when it has no variants, so a sequence
    that never opted into A/B behaves exactly as it did before. The first time
    a step with variants is reached the draw is written to enrollment_variants;
    every later call for the same enrollment and step returns that same row.

    A retired arm (`is_active = 0`, set by a promotion) is never drawn again, so
    a lead who was heading for the losing variant is re-drawn among the arms that
    are still live and the assignment is overwritten. Only a promotion can retire
    an arm, and a promotion only happens when the winner already leads on real
    sends, so the re-draw moves people towards the better copy rather than
    randomly flipping them.

    The base row is still the family anchor even when it is the retired one: the
    A/B group is identified by the step the variants point at, not by which arm
    happens to be winning.
    """
    base = conn.execute(
        """SELECT * FROM sequence_steps WHERE sequence_id = ? AND step_order = ?
           AND variant_of IS NULL ORDER BY id LIMIT 1""",
        (sequence_id, step_order),
    ).fetchone()
    if base is None:
        return None
    variants = list(conn.execute(
        """SELECT * FROM sequence_steps WHERE sequence_id = ? AND variant_of = ?
           ORDER BY id""",
        (sequence_id, base["id"]),
    ))
    live = [step for step in variants if _is_active(step)]
    if not variants:
        return base
    candidates = ([base] if _is_active(base) else []) + live
    if not candidates:
        # Every arm of this family has been retired. Nothing honest to send.
        return None

    stored = conn.execute(
        """SELECT variant_step_id FROM enrollment_variants
           WHERE enrollment_id = ? AND base_step_id = ?""",
        (enrollment_id, base["id"]),
    ).fetchone()
    if stored:
        for step in candidates:
            if step["id"] == stored["variant_step_id"]:
                return step
        # The stored arm was retired by a promotion or deleted outright. Fall
        # through and draw again among the live arms rather than sending a copy
        # the sequence no longer offers.

    chosen = pick_variant(enrollment_id, base["id"], candidates)
    conn.execute(
        """INSERT INTO enrollment_variants
           (enrollment_id, base_step_id, variant_step_id, assigned_at)
           VALUES (?,?,?,?)
           ON CONFLICT(enrollment_id, base_step_id) DO UPDATE SET
             variant_step_id = excluded.variant_step_id,
             assigned_at = excluded.assigned_at""",
        (enrollment_id, base["id"], chosen["id"], utcnow()),
    )
    return chosen


def variant_for_send(conn, enrollment_id: str, step):
    """The variant id to stamp on the outbound message, or None.

    `choose_step` returns a step row, but "was this a test send?" is a property
    of the base step's family, not of the row we happened to pick: the control
    arm of an A/B step is itself the base row. Recording None for the control
    would make it indistinguishable from a sequence that never had a variant,
    so the stored assignment is the source of truth here.
    """
    base_id = step["variant_of"] or step["id"]
    row = conn.execute(
        """SELECT variant_step_id FROM enrollment_variants
           WHERE enrollment_id = ? AND base_step_id = ?""",
        (enrollment_id, base_id),
    ).fetchone()
    return row["variant_step_id"] if row else None


# --------------------------------------------------- per-variant report (LR-15)
#
# A total cannot be compared with anything, so every number below is computed
# from the arm it belongs to: a variant's reply rate is that variant's replies
# over *that variant's* sends. Anything else is a campaign number wearing a
# variant's name.
#
# It lives here rather than in the route because the promotion decision (LR-16)
# has to read the same numbers the report shows. Two implementations of "how
# many sends did this arm get" is how a winner gets promoted on numbers nobody
# can find in the report afterwards.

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


def variant_arms(conn, sequence_id: str, floor: int) -> list[dict]:
    """Per-arm sent / replies / reply_rate / bounces for one sequence.

    Attribution rules, because they decide whether the comparison means anything:

      * sent — outbound message rows carrying a `variant_step_id`, minus the ones
        the provider refused. The column exists precisely so an A/B arm is still
        known after the fact, including the control arm (which records its own
        step id).

      * replies — an inbound message has no `enrollment_id` (the webhook links it
        to a contact, not to a send), so a reply is matched to the send it
        answers: same contact, received at or after that send. One reply answers
        one send, hence the EXISTS-per-send, so a chatty lead cannot make a
        variant look better than it is.

      * bounces — hard bounces only, read from the stored provider event and
        joined on Message-Id, the same rule the deliverability guard uses.

    Ordering is by (step_order, control first, step id) and the rates are
    rounded, so the response diffs cleanly between runs. Arms below the floor are
    still reported with their real numbers, marked `sample_size: low`, and carry
    a warning: hiding a thin arm is how a losing variant quietly becomes the
    winner.
    """
    not_sent = ",".join("?" * len(_NOT_SENT_STATUSES))

    steps = rows(conn.execute(
        """SELECT id, step_order, subject_template, variant_of, variant_weight,
                  COALESCE(is_active, 1) AS is_active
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

    # A send can name an arm whose step row has since been edited away. Report
    # those under their own id instead of dropping real sends.
    known = {st["id"] for st in chosen}
    for variant_id in sorted(set(counts) - known):
        chosen.append({"id": variant_id, "step_order": None, "subject_template": None,
                       "variant_of": None, "variant_weight": None, "is_active": 1})

    def order_key(st: dict) -> tuple:
        return (
            st["step_order"] if st["step_order"] is not None else 10 ** 6,
            1 if st["variant_of"] else 0,   # control arm first
            st["id"],
        )

    arms = []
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
        arms.append({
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
            "is_active": bool(st["is_active"] if st["is_active"] is not None else 1),
        })
    return arms


# ---------------------------------------------------- winner promotion (LR-16)
#
# Resquared "automatically picks a winner". The honest version of that is a
# decision you can audit: two bars that both have to be cleared, and a written
# record of every check — including the ones that concluded "not yet".
#
# The two bars answer different questions and neither implies the other:
#
#   * minimum sample per arm — is there enough data for a rate to mean anything
#     at all? An arm with 4 sends can show a 25% reply rate by accident.
#   * minimum absolute lift — is the gap big enough to be worth acting on? Two
#     500-send arms at 3.0% and 3.2% clear any sample floor and still do not
#     justify retiring copy over one extra reply.
#
# Refusing is the default. Promotion rewrites who receives what, so the system
# only does it when the evidence is unambiguous, and it deactivates the loser
# instead of deleting it: the retired arm and every message it sent stay as the
# evidence that the decision was right.

PROMOTED = "promoted"
NO_DECISION = "no_decision"
NOOP = "noop"


def _pct(rate: float | None) -> str:
    return "no data" if rate is None else f"{rate * 100:.1f}%"


def _arm_label(arm: dict) -> str:
    """How a decision row names an arm: its subject if it has one, else its id."""
    return arm["subject"] or f"{arm['arm']} step {arm['variant_step_id']}"


def _family_key(arm: dict) -> str | None:
    """The step id that owns this arm's A/B family (None when it has no family)."""
    if arm["step_order"] is None:
        return None   # a send whose step row is gone: nothing to compare it with
    return arm["variant_of"] or arm["variant_step_id"]


def variant_families(arms: list[dict]) -> dict[str, list[dict]]:
    """Group arms by the A/B family they belong to, dropping anything unsplittable."""
    families: dict[str, list[dict]] = {}
    for arm in arms:
        key = _family_key(arm)
        if key is None:
            continue
        families.setdefault(key, []).append(arm)
    return {key: fam for key, fam in families.items() if len(fam) > 1}


def decide_variant(arms: list[dict], *, min_sample: int, min_lift: float) -> dict:
    """Decide one A/B family. Pure: it reads arm dicts and returns a verdict.

    Returns a dict with `decision` (promoted / no_decision / noop), `reason`
    (a stable slug), `explanation` (the sentence a human reads), the winner and
    loser arms when there is a winner, and `lift` in reply-rate points.

    Order of checks matters: sample first, then the gap. A "winner" chosen from
    two thin arms is noise, and reporting it as a lift-below-bar miss would imply
    the numbers had been compared when they should not have been.
    """
    floor = int(min_sample)
    bar = float(min_lift)
    thresholds = {"min_sample": floor, "min_lift": bar}
    live = [a for a in arms if a.get("is_active", True)]

    if len(live) < 2:
        return {
            "decision": NOOP,
            "reason": "already_promoted",
            "explanation": (
                "this A/B group already has a single live arm, so a previous "
                "promotion has been applied and there is nothing left to compare"
            ),
            "winner": None, "loser": None, "lift": None, "thresholds": thresholds,
        }

    thin = sorted(live, key=lambda a: (a["sent"], a["variant_step_id"]))[0]
    if thin["sent"] < floor:
        return {
            "decision": NO_DECISION,
            "reason": "insufficient_sample",
            "explanation": (
                f"{_arm_label(thin)} has {thin['sent']} sends and the floor is "
                f"{floor}: a rate on that few sends is noise, so nothing was promoted"
            ),
            "winner": None, "loser": None, "lift": None, "thresholds": thresholds,
        }

    ranked = sorted(live, key=lambda a: (-(a["reply_rate"] or 0.0), a["variant_step_id"]))
    best, second = ranked[0], ranked[1]
    if best["reply_rate"] is None or second["reply_rate"] is None:
        return {
            "decision": NO_DECISION,
            "reason": "no_rate",
            "explanation": "at least one arm has no reply rate to compare, so nothing was promoted",
            "winner": None, "loser": None, "lift": None, "thresholds": thresholds,
        }
    if best["reply_rate"] == second["reply_rate"]:
        return {
            "decision": NO_DECISION,
            "reason": "tie",
            "explanation": (
                f"{_arm_label(best)} and {_arm_label(second)} both reply at "
                f"{_pct(best['reply_rate'])} on {best['sent']} and {second['sent']} "
                "sends: a tie is not a winner"
            ),
            "winner": None, "loser": None, "lift": 0.0, "thresholds": thresholds,
        }

    lift = round(best["reply_rate"] - second["reply_rate"], 4)
    if lift < bar:
        return {
            "decision": NO_DECISION,
            "reason": "lift_below_bar",
            "explanation": (
                f"{_arm_label(best)} leads {_arm_label(second)} by "
                f"{lift * 100:.1f} points ({_pct(best['reply_rate'])} vs "
                f"{_pct(second['reply_rate'])}) and the bar is {bar * 100:.1f}: "
                "too close to retire copy over"
            ),
            "winner": None, "loser": None, "lift": lift, "thresholds": thresholds,
        }

    return {
        "decision": PROMOTED,
        "reason": "promoted",
        "explanation": (
            f"{_arm_label(best)} is ahead of {_arm_label(second)} by "
            f"{lift * 100:.1f} points ({_pct(best['reply_rate'])} on {best['sent']} "
            f"sends vs {_pct(second['reply_rate'])} on {second['sent']}), clearing "
            f"the {floor}-send floor and the {bar * 100:.1f}-point bar"
        ),
        "winner": best,
        "loser": second,
        "lift": lift,
        "thresholds": thresholds,
    }


def _arm_numbers(arm: dict) -> dict:
    """The columns a decision row keeps about an arm, so the audit outlives the steps."""
    return {
        "variant_step_id": arm["variant_step_id"],
        "step_order": arm["step_order"],
        "arm": arm["arm"],
        "subject": arm["subject"],
        "sent": arm["sent"],
        "replies": arm["replies"],
        "reply_rate": arm["reply_rate"],
        "bounces": arm["bounces"],
        "is_active": arm["is_active"],
    }


def _decision_detail(outcome: dict, family: list[dict]) -> dict:
    return {
        "min_sample": outcome["thresholds"]["min_sample"],
        "min_lift": outcome["thresholds"]["min_lift"],
        "lift": outcome["lift"],
        "arms": [_arm_numbers(a) for a in family],
        "winner_step_id": outcome["winner"]["variant_step_id"] if outcome["winner"] else None,
        "loser_step_id": outcome["loser"]["variant_step_id"] if outcome["loser"] else None,
    }


def _activity_business(conn, sequence, family: list[dict]) -> str | None:
    """Which business a promotion note hangs off, so it shows up in a timeline.

    `activities.business_id` is NOT NULL, and a sequence has no single business —
    it has an audience. The order of preference is therefore:

      1. the business that received the most sends in this family, so the note
         lands where the test actually happened;
      2. the client those leads were researched for, when they were researched
         for a client (that client is who the outcome matters to);
      3. any business in the workspace, so a real decision is never dropped just
         because its audience has been cleaned up since.

    None only when the workspace has no businesses at all, which cannot coincide
    with a family that has sends.
    """
    ids = [a["variant_step_id"] for a in family]
    slots = ",".join("?" * len(ids))
    not_sent = ",".join("?" * len(_NOT_SENT_STATUSES))
    row = conn.execute(
        f"""SELECT COALESCE(l.client_business_id, m.business_id) AS anchor, COUNT(*) AS n
              FROM messages m
              JOIN enrollments e ON e.id = m.enrollment_id
              LEFT JOIN research_leads l ON l.business_id = m.business_id
             WHERE e.sequence_id = ? AND m.direction = 'outbound'
               AND m.variant_step_id IN ({slots})
               AND COALESCE(m.provider_status, '') NOT IN ({not_sent})
               AND COALESCE(l.client_business_id, m.business_id) IS NOT NULL
             GROUP BY anchor ORDER BY n DESC, anchor LIMIT 1""",
        (sequence["id"], *ids, *_NOT_SENT_STATUSES),
    ).fetchone()
    if row:
        return row["anchor"]
    fallback = conn.execute(
        "SELECT id FROM businesses WHERE workspace_id = ? ORDER BY created_at, id LIMIT 1",
        (sequence["workspace_id"],),
    ).fetchone()
    return fallback["id"] if fallback else None


def _activity_body(sequence_name: str, outcome: dict) -> str:
    winner, loser, lift = outcome["winner"], outcome["loser"], outcome["lift"]
    thresholds = outcome["thresholds"]
    return (
        f"Promoted the A/B winner in \"{sequence_name}\" step "
        f"{winner['step_order']}: \"{_arm_label(winner)}\" replied at "
        f"{_pct(winner['reply_rate'])} ({winner['replies']}/{winner['sent']} sends) "
        f"against \"{_arm_label(loser)}\" at {_pct(loser['reply_rate'])} "
        f"({loser['replies']}/{loser['sent']} sends) — a lift of "
        f"{(lift or 0) * 100:.1f} points, above the {thresholds['min_lift'] * 100:.1f}-point "
        f"bar, with both arms past the {thresholds['min_sample']}-send floor. "
        f"The losing arm is deactivated, not deleted: it keeps its sends and stays "
        f"in the report, and no further send uses it."
    )


def promote_winner(
    conn,
    sequence_id: str,
    *,
    min_sample: int | None = None,
    min_lift: float | None = None,
    actor: str = "hermes-agent",
) -> dict | None:
    """Run the promotion check for every A/B family in one sequence.

    Returns None when the sequence does not exist (the route turns that into a
    404). Otherwise returns the thresholds used and one row per family.

    Writes, in a single transaction:
      * `sequence_steps.is_active = 0` on the arm(s) that lost — the row and its
        message history stay, so the decision remains checkable afterwards;
      * a `sequence_decisions` row for every family that was actually inspected,
        `promoted` or `no_decision`, carrying both arms' numbers;
      * an `activities` note for each promotion, because a campaign owner reads
        the timeline and should see the winner announced where they look.

    Idempotent by construction rather than by convention: a family that already
    has a `promoted` decision is skipped (reason `already_promoted`), and a
    repeated `no_decision` with identical numbers and reason is not re-logged.
    Running the check twice therefore leaves exactly one row per outcome.
    """
    settings = get_settings()
    floor = int(min_sample or settings.variant_sample_floor)
    bar = float(settings.variant_min_lift if min_lift is None else min_lift)

    sequence = conn.execute(
        """SELECT id, workspace_id, name, status FROM sequences WHERE id = ?""",
        (sequence_id,),
    ).fetchone()
    if sequence is None:
        return None

    arms = variant_arms(conn, sequence_id, floor)
    decisions = []
    for base_id, family in variant_families(arms).items():
        order = family[0]["step_order"]
        prior = conn.execute(
            """SELECT 1 FROM sequence_decisions
                WHERE sequence_id = ? AND base_step_id = ? AND decision = ?
                LIMIT 1""",
            (sequence_id, base_id, PROMOTED),
        ).fetchone()
        outcome = decide_variant(family, min_sample=floor, min_lift=bar)
        if prior and outcome["decision"] != NOOP:
            outcome = {
                "decision": NOOP,
                "reason": "already_promoted",
                "explanation": (
                    "this A/B group has a promotion on record, so the check is a "
                    "no-op: re-promoting would re-log a decision already taken"
                ),
                "winner": None, "loser": None, "lift": None,
                "thresholds": outcome["thresholds"],
            }

        entry = {
            "base_step_id": base_id,
            "step_order": order,
            "decision": outcome["decision"],
            "reason": outcome["reason"],
            "explanation": outcome["explanation"],
            "winner": _arm_numbers(outcome["winner"]) if outcome["winner"] else None,
            "loser": _arm_numbers(outcome["loser"]) if outcome["loser"] else None,
            "lift": outcome["lift"],
            "logged": False,
            "activity_id": None,
        }

        if outcome["decision"] == PROMOTED:
            now = utcnow()
            detail = _decision_detail(outcome, family)
            for arm in family:
                if arm["variant_step_id"] == outcome["winner"]["variant_step_id"]:
                    continue
                conn.execute(
                    "UPDATE sequence_steps SET is_active = 0 WHERE sequence_id = ? AND id = ?",
                    (sequence_id, arm["variant_step_id"]),
                )
            conn.execute(
                """INSERT INTO sequence_decisions
                   (id, workspace_id, sequence_id, base_step_id, step_order, decision,
                    reason, winner_step_id, loser_step_id, min_sample, min_lift, detail, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    new_id(), sequence["workspace_id"], sequence_id, base_id, order,
                    PROMOTED, outcome["reason"],
                    outcome["winner"]["variant_step_id"], outcome["loser"]["variant_step_id"],
                    floor, bar, _json(detail), now,
                ),
            )
            business_id = _activity_business(conn, sequence, family)
            if business_id:
                activity_id = new_id()
                conn.execute(
                    """INSERT INTO activities
                       (id, workspace_id, business_id, client_business_id, kind, body,
                        author, occurred_at, created_at)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    (
                        activity_id, sequence["workspace_id"], business_id, None,
                        "status", _activity_body(sequence["name"], outcome),
                        actor, now, now,
                    ),
                )
                entry["activity_id"] = activity_id
            entry["logged"] = True

        elif outcome["decision"] == NO_DECISION:
            detail = _decision_detail(outcome, family)
            latest = conn.execute(
                """SELECT decision, reason, detail FROM sequence_decisions
                    WHERE sequence_id = ? AND base_step_id = ?
                    ORDER BY created_at DESC, id DESC LIMIT 1""",
                (sequence_id, base_id),
            ).fetchone()
            same = (
                latest is not None
                and latest["decision"] == NO_DECISION
                and latest["reason"] == outcome["reason"]
                and latest["detail"] == _json(detail)
            )
            if not same:
                conn.execute(
                    """INSERT INTO sequence_decisions
                       (id, workspace_id, sequence_id, base_step_id, step_order, decision,
                        reason, winner_step_id, loser_step_id, min_sample, min_lift, detail, created_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        new_id(), sequence["workspace_id"], sequence_id, base_id, order,
                        NO_DECISION, outcome["reason"], None, None,
                        floor, bar, _json(detail), utcnow(),
                    ),
                )
                entry["logged"] = True

        decisions.append(entry)

    conn.commit()
    return {
        "sequence_id": sequence_id,
        "min_sample": floor,
        "min_lift": bar,
        "decisions": decisions,
        "promoted": sum(1 for d in decisions if d["decision"] == PROMOTED),
        "no_decision": sum(1 for d in decisions if d["decision"] == NO_DECISION),
        "noop": sum(1 for d in decisions if d["decision"] == NOOP),
    }


def _json(value: dict) -> str:
    """Stable JSON for the detail column, so an identical re-run compares equal."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"))
