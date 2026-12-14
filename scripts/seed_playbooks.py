#!/usr/bin/env python3
"""Install the vertical playbook sequences into a workspace.

Idempotent: a playbook whose sequence name already exists in the workspace is
skipped, so re-running never duplicates sequences or steps. Playbooks land as
drafts so a skeleton cannot start sending before someone edits and activates it.

Examples:
    python3 scripts/seed_playbooks.py --list
    python3 scripts/seed_playbooks.py --workspace e2e-settings
    python3 scripts/seed_playbooks.py --all
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import playbooks  # noqa: E402
from app.db import connect, init_db  # noqa: E402


def resolve_workspaces(conn, ref: str | None, all_workspaces: bool) -> list[dict]:
    if all_workspaces:
        rows = conn.execute(
            "SELECT id, name, slug FROM workspaces ORDER BY created_at, rowid"
        ).fetchall()
        if not rows:
            raise SystemExit("no workspaces exist yet; create one in the app first")
        return [dict(r) for r in rows]
    if ref:
        row = conn.execute(
            "SELECT id, name, slug FROM workspaces WHERE id = ? OR slug = ?",
            (ref, ref),
        ).fetchone()
        if not row:
            raise SystemExit(f"workspace not found: {ref}")
        return [dict(row)]
    row = conn.execute(
        "SELECT id, name, slug FROM workspaces ORDER BY created_at, rowid LIMIT 1"
    ).fetchone()
    if not row:
        raise SystemExit("no workspaces exist yet; create one in the app first")
    return [dict(row)]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--workspace", help="workspace id or slug (default: oldest workspace)")
    ap.add_argument("--all", action="store_true", help="install into every workspace")
    ap.add_argument("--keys", help="comma-separated playbook keys (default: all five)")
    ap.add_argument("--list", action="store_true", help="list the available playbooks")
    ap.add_argument("--json", action="store_true", help="print machine-readable JSON")
    args = ap.parse_args(argv)

    keys = [k.strip() for k in args.keys.split(",")] if args.keys else None

    if args.list:
        if args.json:
            print(
                json.dumps(
                    {
                        "disclaimer": playbooks.DISCLAIMER,
                        "playbooks": [playbooks.public_playbook(p) for p in playbooks.PLAYBOOKS],
                    },
                    indent=2,
                )
            )
        else:
            print(playbooks.DISCLAIMER)
            for p in playbooks.PLAYBOOKS:
                print(
                    f"  {p['key']}: {playbooks.sequence_name(p)} "
                    f"({len(p['steps'])} steps, {p['vertical']})"
                )
        return 0

    if keys:
        unknown = [k for k in keys if playbooks.get_playbook(k) is None]
        if unknown:
            print(f"error: unknown playbook key(s): {', '.join(unknown)}", file=sys.stderr)
            return 2

    init_db()
    conn = connect()
    try:
        workspaces = resolve_workspaces(conn, args.workspace, args.all)
        results = []
        for ws in workspaces:
            res = playbooks.install(conn, ws["id"], keys)
            conn.commit()
            res["workspace"] = ws
            results.append(res)
    finally:
        conn.close()

    if args.json:
        print(json.dumps({"results": results}, indent=2))
        return 0

    for res in results:
        ws = res["workspace"]
        print(
            f"{ws['name']} ({ws['slug']}): "
            f"{len(res['installed'])} installed, {len(res['skipped'])} skipped"
        )
        for item in res["installed"]:
            print(f"  + {item['name']} — {item['steps']} steps, draft")
        for item in res["skipped"]:
            print(f"  = {item['name']} — already installed ({item['sequence_id'][:8]})")
    print(playbooks.DISCLAIMER)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
