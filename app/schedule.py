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
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .db import utcnow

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
    if not variants:
        return base

    stored = conn.execute(
        """SELECT variant_step_id FROM enrollment_variants
           WHERE enrollment_id = ? AND base_step_id = ?""",
        (enrollment_id, base["id"]),
    ).fetchone()
    if stored:
        for step in (base, *variants):
            if step["id"] == stored["variant_step_id"]:
                return step
        # The chosen variant was deleted. Fall through and draw again rather
        # than sending a copy that no longer exists.

    chosen = pick_variant(enrollment_id, base["id"], [base, *variants])
    conn.execute(
        """INSERT OR IGNORE INTO enrollment_variants
           (enrollment_id, base_step_id, variant_step_id, assigned_at)
           VALUES (?,?,?,?)""",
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
