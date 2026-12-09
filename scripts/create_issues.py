#!/usr/bin/env python3
"""Create the LocalReach issue backlog on GitHub from docs/plans/backlog-2026-12.json.

Idempotent: a state file records which backlog ids already have issue numbers, so
re-running creates only what is missing. Labels are created with --force before use,
because `gh issue create --label` fails on a label that does not exist yet.

Usage:
    python3 scripts/create_issues.py --dry-run
    python3 scripts/create_issues.py
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BACKLOG = ROOT / "docs" / "plans" / "backlog-2026-12.json"
STATE = ROOT / "docs" / "plans" / "backlog-2026-12.state.json"

LABEL_COLORS = {
    "enrichment": "1d76db",
    "deliverability": "b60205",
    "ui": "5319e7",
    "experiments": "0e8a16",
    "reporting": "fbca04",
    "auth": "d93f0b",
}
STATE_COLORS = {
    "auto:ready": "0e8a16",
    "auto:running": "fbca04",
    "auto:blocked": "b60205",
    "auto:done": "5319e7",
    "auto:needs-human": "d93f0b",
}


def run(args: list[str], *, input_text: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        args,
        cwd=ROOT,
        input=input_text,
        text=True,
        capture_output=True,
        check=False,
    )


def ensure_labels(issues: list[dict]) -> None:
    wanted: dict[str, str] = dict(STATE_COLORS)
    for issue in issues:
        area = issue["area"]
        wanted[f"area:{area}"] = LABEL_COLORS.get(area, "ededed")
        wanted[f"wave:{issue['wave']}"] = "c5def5"
        wanted[f"priority:{issue['priority']}"] = {
            "p0": "b60205",
            "p1": "fbca04",
            "p2": "c2e0c6",
        }[issue["priority"]]

    for name, color in wanted.items():
        result = run(["gh", "label", "create", name, "--color", color, "--force"])
        if result.returncode != 0:
            print(f"  label {name}: {result.stderr.strip()}", file=sys.stderr)


def labels_for(issue: dict) -> list[str]:
    labels = [
        f"area:{issue['area']}",
        f"wave:{issue['wave']}",
        f"priority:{issue['priority']}",
        "auto:ready" if issue.get("ready") else "auto:needs-human",
    ]
    return labels


def issue_title(issue: dict) -> str:
    return f"[{issue['id']}] {issue['title']}"


def issue_body(issue: dict) -> str:
    deps = ", ".join(issue["depends_on"]) if issue["depends_on"] else "none"
    header = (
        f"> Backlog id **{issue['id']}** · wave {issue['wave']} · "
        f"priority {issue['priority']} · depends on: {deps}\n\n"
    )
    return header + issue["body"] + "\n"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--only", help="create a single backlog id, e.g. LR-01")
    args = parser.parse_args()

    backlog = json.loads(BACKLOG.read_text())
    issues = backlog["issues"]
    if args.only:
        issues = [i for i in issues if i["id"] == args.only]
        if not issues:
            print(f"no backlog entry with id {args.only}", file=sys.stderr)
            return 2

    state: dict[str, dict] = {}
    if STATE.exists():
        state = json.loads(STATE.read_text())

    if not args.dry_run:
        ensure_labels(issues)

    created = 0
    for issue in issues:
        ident = issue["id"]
        if ident in state:
            print(f"skip   {ident}  #{state[ident]['number']}  {issue['title']}")
            continue

        labels = labels_for(issue)
        label_args: list[str] = []
        for label in labels:
            label_args += ["--label", label]

        if args.dry_run:
            print(f"would  {ident}  [{issue['priority']}/w{issue['wave']}]  {issue['title']}")
            print(f"         labels: {', '.join(labels)}")
            continue

        result = run(
            [
                "gh",
                "issue",
                "create",
                "--title",
                issue_title(issue),
                "--body-file",
                "-",
                *label_args,
            ],
            input_text=issue_body(issue),
        )
        if result.returncode != 0:
            print(f"FAIL   {ident}: {result.stderr.strip()}", file=sys.stderr)
            continue

        url = result.stdout.strip().splitlines()[-1].strip()
        number = int(url.rstrip("/").rsplit("/", 1)[-1])
        state[ident] = {"number": number, "url": url, "title": issue["title"]}
        STATE.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
        created += 1
        print(f"created {ident}  #{number}  {issue['title']}")

    if not args.dry_run:
        print(f"\n{created} created, {len(state)} total tracked, {len(backlog['issues'])} in backlog")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
