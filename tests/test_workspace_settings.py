"""LR-21: a workspace's sending identity is editable after creation.

The address and daily cap used to be INSERT-only, so a city-only address like
"Marietta, OH" shipped in every CAN-SPAM footer with no way to fix it short of a
manual SQL update. These tests pin the contract of the edit route: scoped to one
workspace, cap clamped to a floor of 1, and a missing street number reported as
a warning rather than a refusal so the operator can save and keep working.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import compliance
from app.db import init_db
from app.main import app

INDEX = Path(__file__).resolve().parents[1] / "app" / "static" / "index.html"


@pytest.fixture(scope="module", autouse=True)
def _db():
    init_db()


@pytest.fixture()
def client():
    import os

    return TestClient(app, headers={"Authorization": f"Bearer {os.environ['API_TOKEN']}"})


def _workspace(client, slug: str, **extra) -> dict:
    payload = {
        "name": f"{slug} Co",
        "slug": slug,
        "physical_address": "1 Main St, Lisbon, OH 44432",
        "daily_send_cap": 40,
    }
    payload.update(extra)
    r = client.post("/api/workspaces", json=payload)
    assert r.status_code == 200, r.text
    return r.json()


def test_patch_edits_address_cap_and_name_and_overview_reflects_it(client):
    ws = _workspace(client, "lr21-edit")
    r = client.patch(
        f"/api/workspaces/{ws['id']}",
        json={
            "name": "Renamed Co",
            "physical_address": "1234 Market St, Wheeling, WV 26003",
            "daily_send_cap": 75,
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["name"] == "Renamed Co"
    assert body["physical_address"] == "1234 Market St, Wheeling, WV 26003"
    assert body["daily_send_cap"] == 75
    assert body["warnings"] == []
    assert body["clamped"] is False

    ov = client.get(f"/api/overview?workspace_id={ws['id']}").json()["workspace"]
    assert ov["name"] == "Renamed Co"
    assert ov["physical_address"] == "1234 Market St, Wheeling, WV 26003"
    assert ov["daily_send_cap"] == 75

    listed = {w["id"]: w for w in client.get("/api/workspaces").json()}
    assert listed[ws["id"]]["daily_send_cap"] == 75


def test_patch_is_partial_and_scoped_to_one_workspace(client):
    a = _workspace(client, "lr21-scope-a")
    b = _workspace(client, "lr21-scope-b")
    r = client.patch(f"/api/workspaces/{a['id']}", json={"daily_send_cap": 12})
    assert r.status_code == 200, r.text
    assert r.json()["daily_send_cap"] == 12
    assert r.json()["physical_address"] == a["physical_address"]

    listed = {w["id"]: w for w in client.get("/api/workspaces").json()}
    assert listed[b["id"]]["daily_send_cap"] == 40
    assert listed[b["id"]]["physical_address"] == b["physical_address"]


def test_city_only_address_warns_instead_of_blocking(client):
    ws = _workspace(client, "lr21-warn")
    r = client.patch(f"/api/workspaces/{ws['id']}", json={"physical_address": "Marietta, OH"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["physical_address"] == "Marietta, OH"
    assert body["warnings"], body
    assert "no street number" in body["warnings"][0].lower()

    fixed = client.patch(
        f"/api/workspaces/{ws['id']}",
        json={"physical_address": "220 Front St, Marietta, OH 45750"},
    ).json()
    assert fixed["warnings"] == []


def test_address_warning_rule():
    assert compliance.address_warnings("Marietta, OH")
    assert compliance.address_warnings("")
    assert compliance.address_warnings("Lowell, Ohio") != []
    assert compliance.address_warnings("123 Main St, Lowell, OH 45744") == []
    assert compliance.address_warnings("12A King St, Lowell, OH") == []
    assert compliance.address_warnings("PO Box 42, Lowell, OH 45744") == []


def test_cap_is_clamped_to_a_floor_of_one(client):
    ws = _workspace(client, "lr21-clamp")
    for bad in (0, -25):
        r = client.patch(f"/api/workspaces/{ws['id']}", json={"daily_send_cap": bad})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["daily_send_cap"] == 1
        assert body["clamped"] is True
    ok = client.patch(f"/api/workspaces/{ws['id']}", json={"daily_send_cap": 250}).json()
    assert ok["daily_send_cap"] == 250
    assert ok["clamped"] is False


def test_unknown_workspace_is_404(client):
    r = client.patch("/api/workspaces/does-not-exist", json={"daily_send_cap": 10})
    assert r.status_code == 404


def test_blank_name_or_address_is_rejected_and_leaves_row_untouched(client):
    ws = _workspace(client, "lr21-blank")
    before = client.get("/api/workspaces").json()
    before = next(w for w in before if w["id"] == ws["id"])
    for field in ("name", "physical_address"):
        r = client.patch(f"/api/workspaces/{ws['id']}", json={field: "   "})
        assert r.status_code == 422, r.text
    after = next(w for w in client.get("/api/workspaces").json() if w["id"] == ws["id"])
    assert after["name"] == before["name"]
    assert after["physical_address"] == before["physical_address"]


def test_api_is_still_authenticated(client):
    ws = _workspace(client, "lr21-auth")
    anon = TestClient(app)
    r = anon.patch(f"/api/workspaces/{ws['id']}", json={"daily_send_cap": 5})
    assert r.status_code in (401, 403), r.text


def test_spa_exposes_settings_modal_with_pre_save_address_warning():
    """The warning has to be reachable before Save, not only after a response."""
    html = INDEX.read_text()
    assert 'id="ovSettings"' in html
    assert "function settingsModal()" in html
    assert 'id="setAddrWarn"' in html
    assert "function addressNeedsNumber" in html
    assert 'method: "PATCH"' in html
    assert '"/api/workspaces/" + encodeURIComponent' in html
