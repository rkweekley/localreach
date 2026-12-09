#!/usr/bin/env python3
"""Pick the next backlog issue the autonomous loop may work on.

Eligibility is decided from live GitHub state, not from the JSON file alone, so a
hand-closed or hand-blocked issue is respected without editing the backlog.

An issue is eligible when:
  - backlog `ready` is true (wave 6 is human-gated, never picked)
  - every id in `depends_on` has a CLOSED issue
  - its own issue is OPEN
  - it does not carry auto:running (claimed) or auto:blocked (gave up)
  - it does not carry auto:done

Order: priority p0 -> p1 -> p2, then wave ascending, then id ascending.

Prints one JSON object on stdout, or nothing and exit 3 when the backlog is drained.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BACKLOG = ROOT / "docs" / "plans" / "backlog-2026-12.json"
STATE = ROOT / "docs" / "plans" / "backlog-2026-12.state.json"

PRIORITY_ORDER = {"p0": 0, "p1": 1, "p2": 2}


def gh_issues() -> dict[str, dict]:
    result = subprocess.run(
        [
            "gh",
            "issue",
            "list",
            "--state",
            "all",
            "--limit",
            "300",
            "--json",
            "number,title,state,labels",
        ],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise SystemExit(f"gh issue list failed: {result.stderr.strip()}")

    by_title: dict[str, dict] = {}
    for issue in json.loads(result.stdout or "[]"):
        title = issue.get("title", "")
        if title.startswith("[LR-"):
            ident = title[1 : title.index("]")]
            by_title[ident] = issue
    return by_title


def main() -> int:
    if not BACKLOG.exists():
        print(f"missing backlog: {BACKLOG}", file=sys.stderr)
        return 2
    backlog = json.loads(BACKLOG.read_text())
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    live = gh_issues()

    closed_ids = {
        ident for ident, issue in live.items() if issue["state"].upper() == "CLOSED"
    }

    candidates = []
    skipped = []
    for issue in backlog["issues"]:
        ident = issue["id"]
        if not issue.get("ready"):
            skipped.append((ident, "human-gated"))
            continue

        missing = [d for d in issue["depends_on"] if d not in closed_ids]
        if missing:
            skipped.append((ident, f"waiting on {','.join(missing)}"))
            continue

        entry = live.get(ident)
        if entry is None:
            skipped.append((ident, "no GitHub issue yet"))
            continue
        if entry["state"].upper() == "CLOSED":
            skipped.append((ident, "closed"))
            continue

        names = {label["name"] for label in entry["labels"]}
        if "auto:running" in names:
            skipped.append((ident, "claimed"))
            continue
        if "auto:blocked" in names:
            skipped.append((ident, "blocked"))
            continue
        if "auto:done" in names:
            skipped.append((ident, "done"))

        candidates.append(
            (
                PRIORITY_ORDER.get(issue["priority"], 9),
                issue["wave"],
                ident,
                issue,
                entry["number"],
            )
        )

    if not candidates:
        for ident, why in skipped:
            print(f"  skip {ident}: {why}", file=sys.stderr)
        return 3

    candidates.sort(key=lambda row: (row[0], row[1], row[2]))
    _, _, ident, issue, number = candidates[0]

    print(
        json.dumps(
            {
                "id": ident,
                "number": number,
                "title": issue["title"],
                "wave": issue["wave"],
                "priority": issue["priority"],
                "area": issue["area"],
                "depends_on": issue["depends_on"],
                "body": issue["body"],
                "remaining": len(candidates),
                "state_number": state.get(ident, {}).get("number"),
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
