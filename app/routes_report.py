"""Client report endpoint: the white-label delivery report for one workspace.

Mounted with the same bearer-token dependency as every operator route. The
report is read-only and derives its figures from `app/report.py`, which reuses
the digest's stored queries; no provider is called and nothing is written.
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

from . import report
from .db import connect

router = APIRouter(prefix="/api", tags=["reports"])


@router.get("/report/{workspace_id}")
def get_report(workspace_id: str, start: str | None = None, end: str | None = None) -> dict:
    """Return one workspace's branded delivery report for an inclusive period.

    `start`/`end` are ISO dates or timestamps. With neither supplied the report
    covers the 30 days ending today (UTC). Unknown workspaces are 404 and
    unparseable or reversed bounds are 400.
    """
    default_start, default_end = report.default_period()
    start = start or default_start
    end = end or default_end
    conn = connect()
    try:
        try:
            return report.build(conn, workspace_id, start, end)
        except ValueError as exc:
            text = str(exc)
            if "does not exist" in text:
                raise HTTPException(status_code=404, detail="workspace not found") from exc
            raise HTTPException(status_code=400, detail=text) from exc
    finally:
        conn.close()
