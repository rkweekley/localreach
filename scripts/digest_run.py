#!/usr/bin/env python3
"""Render the LocalReach weekly digest, and send it only when asked.

Rendering and delivery are separate on purpose. The default run reads the
database, prints the plain-text digest, and writes nothing else; adding
`--html-out` saves the HTML body for a mail client or a preview. Nothing leaves
the machine unless `--to` is passed, and even then `DRY_RUN=1` (the app default)
short-circuits before the transport is touched.

Typical Monday run:

    python scripts/digest_run.py                      # last 7 days, printed
    python scripts/digest_run.py --days 7 --html-out /tmp/digest.html
    python scripts/digest_run.py --to me@example.com  # send attempt; DRY_RUN decides

Period flags are inclusive: `--start 2026-12-01 --end 2026-12-07` covers those
seven days, and consecutive digests never double-count the boundary row.
"""

from __future__ import annotations

import argparse
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import digest  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.db import connect, init_db  # noqa: E402

EXIT_OK = 0
EXIT_SEND_FAILED = 1
EXIT_NO_WORKSPACE = 2


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Render and optionally send the LocalReach weekly digest.")
    p.add_argument("--workspace", default="", help="workspace slug or id (default: oldest workspace)")
    p.add_argument("--days", type=int, default=7, help="period length ending yesterday (default: 7)")
    p.add_argument("--start", default="", help="inclusive ISO date, overrides --days")
    p.add_argument("--end", default="", help="inclusive ISO date, overrides --days")
    p.add_argument("--to", default="", help="send the digest here; needs DRY_RUN=0 to leave the box")
    p.add_argument("--html-out", default="", help="write the HTML body to this path")
    p.add_argument("--text-out", default="", help="write the plain-text body to this path")
    return p


def _period(args) -> tuple[str, str]:
    """Resolve the inclusive date window from flags, defaulting to the last week.

    The digest is a Monday-morning report, so the default window ends yesterday
    (Sunday) and covers the seven days before it.
    """
    if args.start and args.end:
        return args.start, args.end
    end = date.fromisoformat(args.end) if args.end else date.today() - timedelta(days=1)
    start = date.fromisoformat(args.start) if args.start else end - timedelta(days=max(args.days, 1) - 1)
    if start > end:
        raise SystemExit(f"start {start} is after end {end}")
    return start.isoformat(), end.isoformat()


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    start, end = _period(args)

    init_db()
    conn = connect()
    try:
        try:
            workspace = digest.workspace_or_first(conn, args.workspace)
        except LookupError as exc:
            print(f"digest: no workspace ({exc})", file=sys.stderr)
            return EXIT_NO_WORKSPACE
        data = digest.collect(conn, workspace["id"], start, end)
        message = digest.render(data)
    finally:
        conn.close()

    print(message["text"], end="")
    if args.html_out:
        Path(args.html_out).expanduser().write_text(message["html"], encoding="utf-8")
        print(f"\ndigest: html written to {args.html_out}", file=sys.stderr)
    if args.text_out:
        Path(args.text_out).expanduser().write_text(message["text"], encoding="utf-8")
        print(f"digest: text written to {args.text_out}", file=sys.stderr)

    if not args.to:
        return EXIT_OK

    result = digest.send_digest(get_settings(), args.to, message["subject"], message["text"])
    print(f"digest: send status={result['status']} sent={result['sent']} ({result['detail']})", file=sys.stderr)
    return EXIT_OK if (result["sent"] or result["dry_run"]) else EXIT_SEND_FAILED


if __name__ == "__main__":
    raise SystemExit(main())
