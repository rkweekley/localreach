"""Read the vertical playbooks and install them into a workspace (LR-26)."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from . import playbooks
from .db import connect

router = APIRouter(prefix="/api", tags=["playbooks"])


class InstallPlaybooksIn(BaseModel):
    workspace_id: str
    keys: list[str] | None = None


@router.get("/playbooks")
def list_playbooks() -> dict:
    return {
        "disclaimer": playbooks.DISCLAIMER,
        "playbooks": [playbooks.public_playbook(p) for p in playbooks.PLAYBOOKS],
    }


@router.post("/playbooks/install")
def install_playbooks(body: InstallPlaybooksIn) -> dict:
    conn = connect()
    try:
        ws = conn.execute(
            "SELECT id, name, slug FROM workspaces WHERE id = ?", (body.workspace_id,)
        ).fetchone()
        if not ws:
            raise HTTPException(404, "workspace not found")
        try:
            result = playbooks.install(conn, body.workspace_id, body.keys)
        except ValueError as exc:
            conn.rollback()
            raise HTTPException(422, str(exc)) from exc
        conn.commit()
        result["workspace"] = {"id": ws["id"], "name": ws["name"], "slug": ws["slug"]}
        return result
    finally:
        conn.close()
