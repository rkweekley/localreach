"""The sending pool: several Mailgun domains, one deterministic pick per message.

All mail used to leave a single configured domain, so one reputation incident — a
complaint spike, a blocklisting, a bad week — took the whole funnel down. The pool
lets the sender route around a domain that has gone bad.

What these tests pin:

* A single-domain install is byte-for-byte what it was before: same domain, same
  from-address, no pool lookup changing anything.
* Two enabled domains split traffic by weight, not by coin flip.
* The pick is a function of the message id, so a retry after a timeout returns to
  the domain that may already have accepted the message instead of booking a second
  copy against a different domain's reputation.
* Zero enabled domains falls back to MAILGUN_DOMAIN and says so in the log — the
  send still happens, it is not silently dropped.
* A disabled domain is skipped for a recorded reason, and that reason reaches the
  message row, so "why did this lead come from that domain" stays answerable.
"""

import io
import logging
import os
import urllib.error
from collections import Counter
from email.message import Message

import pytest

from app import config, mailer, routes_campaigns
from app.db import connect, init_db, new_id, utcnow
from app.main import app

AUTH = {"Authorization": f"Bearer {os.environ.get('API_TOKEN', 'test-token')}"}

BASE = "mail.base.test"
WS_SLUG = "sending-pool"


@pytest.fixture(autouse=True)
def _schema():
    init_db()
    yield


# ---------------------------------------------------------------- pool plumbing

_ADDED: list[str] = []


def _add_domain(status="enabled", weight=1, provider="mailgun", reason=None,
                daily_cap=None, domain=None) -> str:
    dom = domain or f"d{new_id()[:6]}.pool.test"
    _ADDED.append(dom)
    conn = connect()
    try:
        conn.execute(
            """INSERT INTO sending_domains
               (id, domain, provider, status, weight, daily_cap, disabled_reason, created_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (new_id(), dom, provider, status, weight, daily_cap, reason, utcnow()),
        )
        conn.commit()
    finally:
        conn.close()
    return dom


@pytest.fixture(autouse=True)
def _pool_cleanup():
    yield
    if not _ADDED:
        return
    marks = ",".join("?" * len(_ADDED))
    conn = connect()
    try:
        conn.execute(f"DELETE FROM sending_domains WHERE domain IN ({marks})", tuple(_ADDED))
        conn.commit()
    finally:
        conn.close()
    _ADDED.clear()


@pytest.fixture
def settings(monkeypatch):
    """A pool-shaped install: the sender lives on the configured Mailgun domain.

    Without this the pool never applies — a sender on its own domain is pinned
    (see `test_a_sender_on_its_own_domain_is_never_rewritten`).
    """
    monkeypatch.setenv("MAILGUN_DOMAIN", BASE)
    monkeypatch.setenv("MAILGUN_SENDER", f"info@{BASE}")
    config.reset_settings_cache()
    yield config.get_settings()
    config.reset_settings_cache()


# ------------------------------------------------------------ the seeded sender

_SEEDED = {"ws": set(), "biz": set(), "seq": set(), "en": set()}


@pytest.fixture
def client():
    from fastapi.testclient import TestClient

    return TestClient(app, headers=AUTH)


@pytest.fixture(scope="module", autouse=True)
def _seed_cleanup():
    yield
    conn = connect()
    try:
        en_ids = tuple(_SEEDED["en"]) or ("",)
        seq_ids = tuple(_SEEDED["seq"]) or ("",)
        biz_ids = tuple(_SEEDED["biz"]) or ("",)
        ws_ids = tuple(_SEEDED["ws"]) or ("",)
        for ids in (en_ids, biz_ids):
            marks = ",".join("?" * len(ids))
            conn.execute(f"DELETE FROM messages WHERE enrollment_id IN ({marks})", ids)
            conn.execute(f"DELETE FROM messages WHERE business_id IN ({marks})", ids)
        marks = ",".join("?" * len(en_ids))
        conn.execute(f"DELETE FROM enrollments WHERE id IN ({marks})", en_ids)
        marks = ",".join("?" * len(seq_ids))
        conn.execute(f"DELETE FROM sequence_steps WHERE sequence_id IN ({marks})", seq_ids)
        conn.execute(f"DELETE FROM sequences WHERE id IN ({marks})", seq_ids)
        marks = ",".join("?" * len(biz_ids))
        conn.execute(f"DELETE FROM contacts WHERE business_id IN ({marks})", biz_ids)
        conn.execute(f"DELETE FROM list_members WHERE business_id IN ({marks})", biz_ids)
        conn.execute(f"DELETE FROM businesses WHERE id IN ({marks})", biz_ids)
        marks = ",".join("?" * len(ws_ids))
        conn.execute(f"DELETE FROM list_members WHERE list_id IN "
                     f"(SELECT id FROM lists WHERE workspace_id IN ({marks}))", ws_ids)
        conn.execute(f"DELETE FROM lists WHERE workspace_id IN ({marks})", ws_ids)
        conn.execute(f"DELETE FROM workspaces WHERE id IN ({marks})", ws_ids)
        conn.commit()
    finally:
        conn.close()


def _workspace(client, slug=WS_SLUG):
    existing = client.get("/api/workspaces").json()
    for w in existing if isinstance(existing, list) else existing.get("items", []):
        if w.get("slug") == slug:
            _SEEDED["ws"].add(w["id"])
            return w["id"]
    r = client.post(
        "/api/workspaces",
        json={"name": "Sending Pool Co", "slug": slug,
              "physical_address": "100 Main St, Lowell, OH 45744"},
    )
    assert r.status_code < 300, r.text
    ws_id = r.json()["id"]
    _SEEDED["ws"].add(ws_id)
    return ws_id


def _business(conn, workspace_id, name, domain):
    bid = new_id()
    conn.execute(
        """INSERT INTO businesses (id, name, website, domain, source, source_ref,
                                   fetched_at, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (bid, name, f"https://{domain}", domain, "agent_lead", workspace_id,
         utcnow(), utcnow(), utcnow()),
    )
    conn.commit()
    _SEEDED["biz"].add(bid)
    return bid


def _seed_sendable(conn, ws):
    """One workspace ready to send step 1: business, verified contact, sequence."""
    bid = _business(conn, ws, "Pool Test Welding", f"pool-seed-{new_id()[:8]}.com")
    cid = new_id()
    conn.execute(
        """INSERT INTO contacts (id, business_id, email, email_status, email_source, verified_at,
                                 is_primary, created_at)
           VALUES (?,?,?,?,?,?,?,?)""",
        (cid, bid, f"owner@{new_id()[:8]}.com", "verified", "website", utcnow(), 1, utcnow()),
    )
    seq = new_id()
    conn.execute(
        """INSERT INTO sequences (id, workspace_id, name, status, send_window, created_at)
           VALUES (?,?,?,'active',NULL,?)""",
        (seq, ws, "Pool Outreach", utcnow()),
    )
    _SEEDED["seq"].add(seq)
    conn.execute(
        """INSERT INTO sequence_steps (id, sequence_id, step_order, channel, subject_template,
                                       body_template, delay_days, created_at)
           VALUES (?,?,?,?,?,?,?,?)""",
        (new_id(), seq, 1, "email", "Template subject", "Template body", 0, utcnow()),
    )
    en = new_id()
    conn.execute(
        """INSERT INTO enrollments (id, sequence_id, business_id, contact_id, status, current_step,
                                    next_send_at, created_at, override_subject, override_body)
           VALUES (?,?,?,?,'active',?,?,?,?,?)""",
        (en, seq, bid, cid, 0, utcnow(), utcnow(), "Pool subject", "Pool body"),
    )
    _SEEDED["en"].add(en)
    conn.commit()
    return en


class _FakeResponse:
    def __init__(self, payload: bytes):
        self._payload = payload

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


# --------------------------------------------------------------- backward compat


def test_a_single_domain_install_is_untouched(settings):
    """No pool rows: MAILGUN_DOMAIN and the configured sender, exactly as before."""
    assert mailer.pool_rows() == []

    pick = mailer.choose_domain("msg-single")
    assert pick["mode"] == "single"
    assert pick["domain"] == BASE
    assert pick["from_email"] == f"info@{BASE}"
    assert pick["note"] == ""

    sent = mailer.send(f"info@{BASE}", "Cyberal", "lead@example.test", "Hi", "Body",
                       message_id="msg-single")
    assert sent["ok"] is True
    assert sent["status"] == "dry_run"
    assert sent["domain"] == BASE
    assert sent["from_email"] == f"info@{BASE}"


def test_a_sender_on_its_own_domain_is_never_rewritten(settings):
    """A client sending as itself must not be quietly rerouted through our domains."""
    _add_domain(weight=5)
    _add_domain(weight=5)

    pick = mailer.choose_domain("msg-client", sender="owner@client-site.test")
    assert pick["mode"] == "pinned"
    assert pick["from_email"] == "owner@client-site.test"
    assert "client-site.test" in pick["note"]


# ------------------------------------------------------------ weighted selection


def test_two_domains_split_traffic_by_weight(settings):
    heavy = _add_domain(weight=3)
    light = _add_domain(weight=1)

    picks = [mailer.choose_domain(f"weighted-{i}") for i in range(400)]
    counts = Counter(p["domain"] for p in picks)

    assert set(counts) == {heavy, light}
    # 3:1 by weight, not a 50/50 coin flip.
    assert counts[heavy] > counts[light] * 2
    # The light domain still carries real traffic.
    assert counts[light] > 40
    # Only the domain moves; the mailbox — the part replies are addressed to — stays.
    assert {p["from_email"] for p in picks} == {f"info@{heavy}", f"info@{light}"}
    assert all(p["mode"] == "pool" for p in picks)


def test_a_zero_weight_domain_is_skipped(settings, caplog):
    live = _add_domain(weight=1)
    idle = _add_domain(weight=0)

    pick = mailer.choose_domain("msg-idle")
    assert pick["domain"] == live
    assert idle in pick["note"] and "weight 0" in pick["note"]


def test_a_non_mailgun_provider_is_skipped(settings):
    live = _add_domain(weight=1)
    other = _add_domain(provider="postmark", weight=50)

    pick = mailer.choose_domain("msg-provider")
    assert pick["domain"] == live
    assert other in pick["note"]


# ---------------------------------------------------------- determinism / retry


def test_the_same_message_id_always_lands_on_the_same_domain(settings):
    a = _add_domain(weight=1)
    b = _add_domain(weight=1)

    first = mailer.choose_domain("retry-me")["domain"]
    assert first in {a, b}

    # A new process reads the pool from scratch; the draw must not move.
    config.reset_settings_cache()
    config.reset_settings_cache()
    assert {mailer.choose_domain("retry-me")["domain"] for _ in range(5)} == {first}


def test_a_retried_send_returns_to_the_same_domain(monkeypatch, settings):
    """A timeout must not book a second copy of the message against a new domain."""
    a = _add_domain(weight=1)
    b = _add_domain(weight=1)

    monkeypatch.setenv("DRY_RUN", "0")
    monkeypatch.setenv("MAILGUN_API_KEY", "test-api-key")
    config.reset_settings_cache()

    urls: list[str] = []

    def fake_urlopen(req, timeout=None):
        urls.append(req.full_url)
        if len(urls) == 1:
            raise urllib.error.HTTPError(req.full_url, 503, "busy", Message(), io.BytesIO(b"busy"))
        return _FakeResponse(b'{"id": "<abc@pool.test>", "message": "Queued"}')

    monkeypatch.setattr(mailer.urllib.request, "urlopen", fake_urlopen)

    sent = mailer.send(f"info@{BASE}", "Cyberal", "lead@example.test", "Hi", "Body",
                       message_id="retry-msg")

    assert sent["ok"] is True, sent
    assert sent["status"] == "accepted"
    assert len(urls) == 2, urls
    # .../v3/<domain>/messages — the retry must address the same domain as the first try.
    domains = {url.split("/")[-2] for url in urls}
    assert len(domains) == 1, urls
    assert domains.pop() in {a, b}
    assert sent["domain"] == domain_of_url(urls[-1])


def domain_of_url(url: str) -> str:
    return url.split("/")[-2]


# ------------------------------------------------------------------- fallbacks


def test_all_disabled_falls_back_to_the_configured_domain(settings, caplog):
    dead = _add_domain(status="disabled", reason="complaint spike")
    paused = _add_domain(status="paused", reason="warming up")

    with caplog.at_level(logging.WARNING, logger="app.mailer"):
        pick = mailer.choose_domain("msg-fallback")

    assert pick["mode"] == "fallback"
    assert pick["domain"] == BASE
    assert pick["from_email"] == f"info@{BASE}"
    assert dead in pick["note"] and "complaint spike" in pick["note"]
    assert paused in pick["note"] and "warming up" in pick["note"]
    # Never a silent drop: the fallback is announced.
    assert any("falling back to" in rec.getMessage() for rec in caplog.records)


def test_the_fallback_still_sends(settings):
    _add_domain(status="disabled", reason="blocklisted")

    sent = mailer.send(f"info@{BASE}", "Cyberal", "lead@example.test", "Hi", "Body",
                       message_id="msg-fallback-send")
    assert sent["ok"] is True
    assert sent["status"] == "dry_run"
    assert sent["domain"] == BASE
    assert "blocklisted" in sent["pool_note"]


# --------------------------------------------------- what lands on the message row


def test_a_disabled_domain_reason_lands_on_the_message_row(client, monkeypatch, settings):
    dead = _add_domain(status="disabled", reason="complaint spike")
    live = _add_domain(weight=1)

    ws = _workspace(client)
    conn = connect()
    try:
        en = _seed_sendable(conn, ws)
    finally:
        conn.close()

    seen = []

    def fake_send(from_email, from_name, to_email, subject, body, **kw):
        seen.append({"from_email": from_email, "message_id": kw.get("message_id")})
        return {"ok": True, "provider_id": "fake-1", "status": "sent", "detail": "",
                "domain": mailer._domain_of(from_email), "from_email": from_email,
                "pool_mode": "pool", "pool_note": ""}

    monkeypatch.setattr(routes_campaigns.mailer, "send", fake_send)

    routes_campaigns.tick(workspace_id=ws)

    assert seen, "tick sent nothing"
    # The tick chose the domain before calling the sender, and the sender agreed.
    assert seen[0]["from_email"] == f"info@{live}"
    assert seen[0]["message_id"]

    conn = connect()
    try:
        row = conn.execute(
            "SELECT from_email, sending_domain, sending_note FROM messages WHERE enrollment_id = ?",
            (en,),
        ).fetchone()
    finally:
        conn.close()

    assert row is not None, "no message row was written"
    assert row["from_email"] == f"info@{live}"
    assert row["sending_domain"] == live
    assert dead in row["sending_note"]
    assert "complaint spike" in row["sending_note"]
