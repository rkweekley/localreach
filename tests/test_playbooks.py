"""LR-26 - vertical playbook sequences.

Five conservative starting points so a campaign does not start from a blank
editor. Pinned here:

  * five verticals exist and their taxonomy hints are real categories;
  * timing is gentle and the skeletons only use merge fields the send worker
    actually fills, with {{booking_url}} owning its own line;
  * the copy is explicitly marked as a starting point, never as proven;
  * install (API, library, and scripts/seed_playbooks.py) is idempotent and
    lands sequences as drafts.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import ai, playbooks, taxonomy
from app.db import connect, init_db, new_id, utcnow
from app.main import app
from app.routes_campaigns import render

AUTH = {"Authorization": "Bearer " + os.environ.get("API_TOKEN", "test-token")}
ROOT = Path(__file__).resolve().parents[1]
TOKEN = re.compile(r"\{\{([a-z_]+)\}\}")

_TRACK = {"ws": set()}


@pytest.fixture(autouse=True)
def _schema():
    init_db()
    yield
    conn = connect()
    try:
        for ws_id in list(_TRACK["ws"]):
            seq_ids = [
                r["id"]
                for r in conn.execute(
                    "SELECT id FROM sequences WHERE workspace_id = ?", (ws_id,)
                ).fetchall()
            ]
            for sid in seq_ids:
                conn.execute("DELETE FROM sequence_steps WHERE sequence_id = ?", (sid,))
            conn.execute("DELETE FROM sequences WHERE workspace_id = ?", (ws_id,))
            conn.execute("DELETE FROM workspaces WHERE id = ?", (ws_id,))
        conn.commit()
    finally:
        conn.close()
    _TRACK["ws"].clear()


def _make_workspace(name: str = "Playbook Co", slug: str | None = None) -> str:
    ws_id = new_id()
    slug = slug or f"pb-{ws_id[:8]}"
    conn = connect()
    try:
        conn.execute(
            "INSERT INTO workspaces (id,name,slug,physical_address,daily_send_cap,created_at) "
            "VALUES (?,?,?,?,?,?)",
            (ws_id, name, slug, "123 Main St, Marietta, OH", 40, utcnow()),
        )
        conn.commit()
    finally:
        conn.close()
    _TRACK["ws"].add(ws_id)
    return ws_id


def _all_templates():
    for p in playbooks.PLAYBOOKS:
        for s in p["steps"]:
            yield p, s, "subject_template", s["subject_template"] or ""
            yield p, s, "body_template", s["body_template"] or ""


def test_five_verticals_cover_the_required_buyer_segments():
    assert [p["key"] for p in playbooks.PLAYBOOKS] == [
        "excavation_contractors",
        "dental_medical",
        "restaurants",
        "professional_services",
        "retail",
    ]
    verticals = " | ".join(p["vertical"].lower() for p in playbooks.PLAYBOOKS)
    for needle in ("excavation", "contractor", "dental", "medical", "restaurant",
                   "professional services", "retail"):
        assert needle in verticals, needle
    for p in playbooks.PLAYBOOKS:
        assert p["taxonomy_categories"], p["key"]
        for cat in p["taxonomy_categories"]:
            assert cat in taxonomy.CATEGORIES, f"{p['key']} names unknown category {cat}"
        assert p["send_window"] == "weekdays_9_16"
        assert p["stop_on_reply"] is True


def test_steps_have_sensible_timing_and_are_complete():
    for p in playbooks.PLAYBOOKS:
        steps = p["steps"]
        assert len(steps) >= 3, p["key"]
        assert [s["step_order"] for s in steps] == list(range(1, len(steps) + 1))
        assert steps[0]["delay_days"] == 0, p["key"]
        delays = [s["delay_days"] for s in steps]
        assert delays == sorted(delays), p["key"]
        gaps = [b - a for a, b in zip(delays, delays[1:])]
        assert all(2 <= g <= 10 for g in gaps), f"{p['key']} gaps {gaps}"
        assert delays[-1] <= 14, f"{p['key']} cadence too long: {delays}"
        for s in steps:
            assert s["channel"] == "email"
            assert s["subject_template"].strip()
            assert s["body_template"].strip()
            assert s["variant_of"] is None


def test_templates_only_use_real_merge_fields_and_booking_owns_its_line():
    seen_fields = set()
    for p, step, field, text in _all_templates():
        fields = TOKEN.findall(text)
        unknown = set(fields) - set(playbooks.MERGE_FIELDS)
        assert not unknown, f"{p['key']} step {step['step_order']} {field}: {unknown}"
        assert fields, f"{p['key']} step {step['step_order']} {field} has no merge field"
        seen_fields.update(fields)
        if field == "subject_template":
            assert "business_name" in fields or "city" in fields, (
                f"{p['key']} step {step['step_order']} subject has no personalization"
            )
        if "{{booking_url}}" in text:
            assert "\n{{booking_url}}\n" in text or text.startswith("{{booking_url}}\n")
    assert {"business_name", "city", "category", "contact_first_name",
            "booking_url", "ai_snippet"} <= seen_fields
    for p in playbooks.PLAYBOOKS:
        assert "Hi {{contact_first_name}}," in p["steps"][0]["body_template"], p["key"]


def test_copy_is_marked_as_a_starting_point_not_proven():
    assert "starting point" in playbooks.DISCLAIMER.lower()
    assert "not proven" in playbooks.DISCLAIMER.lower()
    for p in playbooks.PLAYBOOKS:
        name = playbooks.sequence_name(p)
        assert "starting point" in name.lower()
        assert "proven" not in name.lower()
        for _, _, field, text in _all_templates():
            low = text.lower()
            for claim in ("proven", "guaranteed", "guarantee", "best-in-class"):
                assert claim not in low, f"{p['key']} {field} claims {claim!r}"
    # Every body carries an obvious edit marker rather than ready-to-send copy.
    for p in playbooks.PLAYBOOKS:
        body = p["steps"][0]["body_template"]
        assert "[Add one specific observation here" in body, p["key"]
        assert "[Your name]" in body, p["key"]


def test_skeletons_render_cleanly_with_and_without_a_booking_link():
    ctx = {
        "business_name": "River Valley Excavating",
        "city": "Marietta",
        "state": "OH",
        "category": "construction",
        "contact_first_name": "Dana",
        "booking_url": "https://book.example.test/ryan",
    }
    for p, step, field, text in _all_templates():
        with_link = render(ai.resolve_booking(text, url=ctx["booking_url"]), ctx)
        assert "{{" not in with_link and "}}" not in with_link, (p["key"], field)
        assert with_link.strip()
        if "{{booking_url}}" in text:
            assert ctx["booking_url"] in with_link
        without_link = render(ai.resolve_booking(text, url=""), ctx)
        assert "{{" not in without_link and "}}" not in without_link, (p["key"], field)
        assert ctx["booking_url"] not in without_link
        assert "https://" not in without_link
    # {{ai_snippet}} is filled at send time by the worker, never here.
    body = playbooks.PLAYBOOKS[0]["steps"][1]["body_template"]
    rendered = render(body.replace("{{ai_snippet}}", "Your site mentions septic installs."), ctx)
    assert "Your site mentions septic installs." in rendered
    assert "River Valley Excavating" in rendered


def test_install_is_idempotent_and_creates_drafts_only():
    ws_id = _make_workspace()
    conn = connect()
    try:
        first = playbooks.install(conn, ws_id)
        conn.commit()
        assert len(first["installed"]) == 5
        assert first["skipped"] == []
        second = playbooks.install(conn, ws_id)
        conn.commit()
        assert second["installed"] == []
        assert len(second["skipped"]) == 5
        assert [s["sequence_id"] for s in second["skipped"]] == [
            i["sequence_id"] for i in first["installed"]
        ]

        seqs = conn.execute(
            "SELECT id, name, status, send_window, stop_on_reply FROM sequences "
            "WHERE workspace_id = ? ORDER BY name",
            (ws_id,),
        ).fetchall()
        assert len(seqs) == 5
        assert {s["status"] for s in seqs} == {"draft"}
        assert {s["send_window"] for s in seqs} == {"weekdays_9_16"}
        assert {s["stop_on_reply"] for s in seqs} == {1}
        step_total = 0
        for s in seqs:
            steps = conn.execute(
                "SELECT step_order, channel, delay_days FROM sequence_steps "
                "WHERE sequence_id = ? ORDER BY step_order",
                (s["id"],),
            ).fetchall()
            assert len(steps) == 3
            assert steps[0]["delay_days"] == 0
            step_total += len(steps)
        assert step_total == 15
        # Third run still writes nothing.
        third = playbooks.install(conn, ws_id)
        conn.commit()
        assert len(third["skipped"]) == 5 and third["installed"] == []
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM sequences WHERE workspace_id = ?", (ws_id,)
        ).fetchone()["n"]
        assert count == 5
    finally:
        conn.close()


def test_api_lists_and_installs_playbooks_idempotently():
    client = TestClient(app)
    res = client.get("/api/playbooks", headers=AUTH)
    assert res.status_code == 200
    data = res.json()
    assert len(data["playbooks"]) == 5
    assert "starting point" in data["disclaimer"].lower()
    p0 = data["playbooks"][0]
    assert p0["sequence_name"].endswith("(starting point)")
    assert len(p0["steps"]) == 3
    assert len(p0["steps"][0]["body_template"]) > 0

    missing = client.post(
        "/api/playbooks/install", headers=AUTH, json={"workspace_id": "not-a-workspace"}
    )
    assert missing.status_code == 404

    ws = client.post(
        "/api/workspaces",
        headers=AUTH,
        json={
            "name": "Playbook API Co",
            "slug": f"pb-api-{new_id()[:8]}",
            "physical_address": "200 Putnam St, Marietta, OH",
        },
    )
    assert ws.status_code in (200, 201), ws.text
    ws_id = ws.json()["id"]
    _TRACK["ws"].add(ws_id)

    bad = client.post(
        "/api/playbooks/install",
        headers=AUTH,
        json={"workspace_id": ws_id, "keys": ["nope"]},
    )
    assert bad.status_code == 422
    assert "unknown playbook key" in bad.json()["detail"]

    first = client.post(
        "/api/playbooks/install", headers=AUTH, json={"workspace_id": ws_id}
    )
    assert first.status_code == 200, first.text
    assert len(first.json()["installed"]) == 5
    assert first.json()["skipped"] == []

    again = client.post(
        "/api/playbooks/install", headers=AUTH, json={"workspace_id": ws_id}
    )
    assert again.status_code == 200, again.text
    assert again.json()["installed"] == []
    assert len(again.json()["skipped"]) == 5

    seqs = client.get("/api/sequences", headers=AUTH, params={"workspace_id": ws_id})
    assert seqs.status_code == 200
    rows = seqs.json()
    if isinstance(rows, dict):
        rows = rows.get("sequences", [])
    assert len(rows) == 5
    assert {r["status"] for r in rows} == {"draft"}
    assert {r["steps"] for r in rows} == {3}
    names = {r["name"] for r in rows}
    assert "Playbook: Retail (starting point)" in names


def test_seed_script_installs_idempotently_on_a_fresh_db(tmp_path):
    db_file = tmp_path / "playbooks.db"
    env = dict(os.environ)
    env["LOCALREACH_DB"] = str(db_file)
    env["PYTHONPATH"] = str(ROOT)

    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "from app.db import connect, init_db, new_id, utcnow; init_db(); "
            "c = connect(); c.execute(\"INSERT INTO workspaces "
            "(id,name,slug,physical_address,daily_send_cap,created_at) VALUES (?,?,?,?,?,?)\", "
            "(new_id(),'Seed Co','seed-co','1 Main St, Marietta, OH',40,utcnow())); "
            "c.commit(); c.close()",
            str(ROOT),
        ],
        cwd=str(ROOT),
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )

    first = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "seed_playbooks.py"), "--workspace", "seed-co"],
        cwd=str(ROOT),
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    assert "5 installed, 0 skipped" in first.stdout, first.stdout
    assert "starting point" in first.stdout.lower()

    second = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "seed_playbooks.py"), "--workspace", "seed-co"],
        cwd=str(ROOT),
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    assert "0 installed, 5 skipped" in second.stdout, second.stdout

    listed = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "seed_playbooks.py"), "--list", "--json"],
        cwd=str(ROOT),
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    assert len(json.loads(listed.stdout)["playbooks"]) == 5

    con = sqlite3.connect(db_file)
    try:
        seqs = con.execute("SELECT name, status FROM sequences").fetchall()
        steps = con.execute("SELECT COUNT(*) FROM sequence_steps").fetchone()[0]
    finally:
        con.close()
    assert len(seqs) == 5
    assert {status for _, status in seqs} == {"draft"}
    assert steps == 15
