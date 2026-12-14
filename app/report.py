"""White-label client report: what was delivered this period.

This is the client-facing counterpart to `app/digest.py`, not a second
scorecard. Every email figure and prospect count comes from the digest's own
`QUERIES` through `digest.collect`; the additional figures here are read with
the named SQL in `REPORT_QUERIES` and are never estimated. There are no
benchmarks, targets or industry averages in this module.

The report is branded as the provider and named for the workspace. A workspace
with no stored activity in the period says exactly that instead of presenting
zeros as a delivered result. PDF rendering is deliberately out of scope: the
artifact is the JSON endpoint plus the browser-printable dashboard view.
"""
from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

from . import digest

BRAND_NAME = "Cyberal Solutions"

# Report-only reads. The email and prospect figures are not duplicated here:
# `digest.collect` already answers them from digest.QUERIES.
REPORT_QUERIES: dict[str, str] = {
    "campaign_runs": (
        "SELECT r.id, r.campaign_id, c.name AS campaign_name, r.status,"
        " r.started_at, r.finished_at, r.stats, r.limitations, r.error"
        " FROM campaign_runs r JOIN campaigns c ON c.id = r.campaign_id"
        " WHERE r.workspace_id = ? AND r.started_at >= ? AND r.started_at < ?"
        " ORDER BY r.started_at DESC"
    ),
    "leads_delivered": (
        "SELECT cl.id, cl.business_id, b.name AS business_name, cl.fit, cl.status,"
        " cl.created_at"
        " FROM client_leads cl JOIN businesses b ON b.id = cl.business_id"
        " WHERE cl.workspace_id = ? AND cl.created_at >= ? AND cl.created_at < ?"
        " ORDER BY cl.created_at DESC"
    ),
    "top_signals": (
        "SELECT s.id, s.kind, s.title, s.detail, s.evidence, s.source_url,"
        " s.confidence, s.weight, s.observed_at, b.name AS business_name"
        " FROM lead_signals s JOIN businesses b ON b.id = s.business_id"
        " WHERE s.workspace_id = ? AND s.observed_at >= ? AND s.observed_at < ?"
        " ORDER BY s.weight DESC, s.observed_at DESC LIMIT 5"
    ),
}

NO_ACTIVITY = "No activity in the selected period."


def _json(raw: Any, fallback: Any) -> Any:
    if raw is None or raw == "":
        return fallback
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return fallback


def default_period(today: date | None = None) -> tuple[str, str]:
    """The default range: a 30-day window ending today (UTC), inclusive."""
    end = today or datetime.now(timezone.utc).date()
    return (end - timedelta(days=29)).isoformat(), end.isoformat()


def _as_datetime(label: str, value: str) -> tuple[datetime, bool]:
    try:
        if len(value) == 10 and "T" not in value:
            day = date.fromisoformat(value)
            return datetime.combine(day, time.min, tzinfo=timezone.utc), True
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed, False
    except ValueError as exc:
        raise ValueError(f"{label} must be an ISO date or timestamp") from exc


def validate_period(start: str, end: str) -> tuple[str, str]:
    """Reject unparseable bounds before they reach SQL, and reject reversed ranges."""
    start_dt, _ = _as_datetime("start", start)
    end_dt, end_is_date = _as_datetime("end", end)
    end_bound = end_dt + timedelta(days=1) if end_is_date else end_dt
    if end_bound <= start_dt:
        raise ValueError("end must not be before start")
    return start, end


def build(conn, workspace_id: str, start: str, end: str) -> dict[str, Any]:
    """Build the report dict for one workspace and an inclusive period.

    Raises ValueError for an unknown workspace (same contract as digest.collect)
    or an invalid period. Rendering in the SPA is driven entirely by this dict.
    """
    validate_period(start, end)
    digest_data = digest.collect(conn, workspace_id, start, end)
    end_ts = digest._exclusive(end)
    params = (workspace_id, start, end_ts)

    runs = []
    for row in conn.execute(REPORT_QUERIES["campaign_runs"], params).fetchall():
        runs.append({
            "id": row["id"],
            "campaign_id": row["campaign_id"],
            "campaign_name": row["campaign_name"],
            "status": row["status"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "stats": _json(row["stats"], {}),
            "limitations": _json(row["limitations"], []),
            "error": row["error"],
        })

    leads = [dict(row) for row in conn.execute(REPORT_QUERIES["leads_delivered"], params).fetchall()]
    signals = [dict(row) for row in conn.execute(REPORT_QUERIES["top_signals"], params).fetchall()]

    metrics = digest_data["metrics"]
    has_data = bool(
        digest_data["has_activity"]
        or runs
        or leads
        or signals
    )
    return {
        "brand": {"provider": BRAND_NAME, "label": f"Prepared by {BRAND_NAME}"},
        "workspace": digest_data["workspace"],
        "period": digest_data["period"],
        "has_data": has_data,
        "message": None if has_data else NO_ACTIVITY,
        "campaigns_run": {
            "count": len(runs),
            "distinct_campaigns": len({r["campaign_id"] for r in runs}),
            "runs": runs,
        },
        "prospects_discovered": metrics["new_prospects"],
        "leads_delivered": {"count": len(leads), "leads": leads},
        "emails_sent": metrics["sends"],
        "emails_replied": metrics["replies"],
        "reply_rate": metrics["reply_rate"],
        "bounces": metrics["bounces"],
        "top_signals": signals,
        "next_actions": digest_data["actions"],
        "metrics": metrics,
    }
