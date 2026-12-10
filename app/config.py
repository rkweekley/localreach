"""Settings, loaded once, validated at startup.

The rule this file enforces: a production process must refuse to boot in an
unsafe configuration. Half-configured outreach software is worse than none —
it either sends nothing (so you think it works) or sends without compliance
controls (so it gets your domain blacklisted).

Anything optional degrades to a documented default; anything security-critical
defaults to CLOSED.
"""
from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path

TRUE = {"1", "true", "yes", "on"}


def _b(name: str, default: bool = False) -> bool:
    return os.getenv(name, "1" if default else "0").strip().lower() in TRUE


def _s(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def _i(name: str, default: int) -> int:
    try:
        return int(_s(name) or default)
    except ValueError:
        return default


def _csv(name: str) -> tuple[str, ...]:
    """Comma-separated names, lowercased and deduped. Empty means "none"."""
    raw = _s(name)
    if not raw:
        return ()
    seen: dict[str, None] = {}
    for part in raw.split(","):
        key = part.strip().lower()
        if key:
            seen[key] = None
    return tuple(seen)


# Warm-up curve for a new sending domain: day 1..30 of its life, per day.
# A fresh domain that sends its full ceiling on day one is a burned domain, so
# the ramp starts small and grows step by step. Day 31 onward the domain is
# matured and only its configured `sending_domains.daily_cap` applies. Tune it
# with SEND_RAMP=5,10,15,... (see app/sending.py); a malformed value falls back
# to this table, because a bad knob must never make a domain look warmer.
DEFAULT_SEND_RAMP: tuple[int, ...] = (
    5, 10, 15, 20, 25,
    30, 35, 40, 45, 50,
    60, 70, 80, 90, 100,
    110, 120, 130, 140, 150,
    160, 170, 180, 190, 200,
    210, 220, 230, 240, 250,
)


def _ramp(name: str, default: tuple[int, ...]) -> tuple[int, ...]:
    """Per-day ramp table from a comma-separated env var; junk means default."""
    raw = _s(name)
    if not raw:
        return default
    try:
        table = tuple(int(part) for part in raw.split(",") if part.strip())
    except ValueError:
        return default
    if not table or any(value <= 0 for value in table):
        return default
    return table


# Deliverability guard defaults (LR-09). A sending domain is paused when, over
# the trailing window, its hard-bounce rate or complaint rate reaches the number
# here *and* there is enough volume for the ratio to mean something. The volume
# floors exist because 1 bounce out of 4 sends is 25% and proves nothing; the
# rates are deliberately far above the "healthy sender" line (a hard-bounce rate
# under 2% and complaints under 0.1% is what the receivers want to see) so a bad
# week of list quality does not pause a domain that is fine on the whole. Tune
# them with DELIVERABILITY_* env vars; junk falls back to these, never to a value
# that would pause on the first bounce.
DEFAULT_DELIVERABILITY_WINDOW_DAYS = 7
DEFAULT_BOUNCE_PAUSE_RATE = 0.05
DEFAULT_BOUNCE_PAUSE_MIN_VOLUME = 50
DEFAULT_COMPLAINT_PAUSE_RATE = 0.003
DEFAULT_COMPLAINT_PAUSE_MIN_VOLUME = 100


def _ratio(name: str, default: float) -> float:
    """A rate in (0, 1] from env; zero, negative or junk means the default."""
    try:
        value = float(_s(name) or default)
    except ValueError:
        return default
    return value if 0 < value <= 1 else default


# A/B evidence floor (LR-15). Below this many sends an arm's reply rate is a
# rumour: 1 reply out of 3 sends is 33% and decides nothing. The endpoint reports
# the rate anyway and marks the arm, because hiding a small arm is how a losing
# variant quietly becomes "the winner". Tune with VARIANT_SAMPLE_FLOOR.
DEFAULT_VARIANT_SAMPLE_FLOOR = 30

# Minimum absolute lift for a promotion (LR-16). A reply-rate gap smaller than
# this is inside the noise of a 30-send arm, so the winner is not promoted and
# the decision row says why. Absolute, not relative: "20% better" on a 2% base is
# 0.4 points and worth nothing. Tune with VARIANT_MIN_LIFT (a fraction, e.g. 0.05
# = five percentage points).
DEFAULT_VARIANT_MIN_LIFT = 0.05


@dataclass(frozen=True)
class Settings:
    env: str = "development"
    dry_run: bool = True
    # public surface
    public_base_url: str = "http://localhost:8000"
    api_token: str = ""
    # mailgun
    mailgun_domain: str = ""
    mailgun_api_key: str = ""
    mailgun_api_base: str = "https://api.mailgun.net/v3"
    mailgun_sender: str = ""
    mailgun_sender_name: str = ""
    mailgun_reply_to: str = ""
    mailgun_signing_key: str = ""
    mailgun_webhook_tolerance_s: int = 900
    reply_forward_to: str = ""
    # A scheduling page (cal.com, Calendly, a Google appointment link). Optional
    # on purpose: unset means no booking line anywhere, never a "grab a time
    # here:" with nothing behind it.
    booking_url: str = ""
    # compliance
    unsub_secret: str = ""
    allow_role_addresses: bool = False
    send_tz: str = "America/New_York"
    # Per-domain warm-up curve, day 1..30 of a sending domain's life. Enforced
    # by app/sending.py; see DEFAULT_SEND_RAMP for the default curve.
    send_ramp: tuple[int, ...] = DEFAULT_SEND_RAMP
    # Deliverability guard (LR-09). Enforced by app/deliverability.py: the
    # trailing window, the two rates, and the volume floors below which a rate
    # is not evidence. Relative to `deliverability_window_days`.
    deliverability_window_days: int = DEFAULT_DELIVERABILITY_WINDOW_DAYS
    bounce_pause_rate: float = DEFAULT_BOUNCE_PAUSE_RATE
    bounce_pause_min_volume: int = DEFAULT_BOUNCE_PAUSE_MIN_VOLUME
    complaint_pause_rate: float = DEFAULT_COMPLAINT_PAUSE_RATE
    complaint_pause_min_volume: int = DEFAULT_COMPLAINT_PAUSE_MIN_VOLUME
    # Sends an A/B arm needs before its reply rate is worth reading (LR-15).
    variant_sample_floor: int = DEFAULT_VARIANT_SAMPLE_FLOOR
    # How far ahead the winner has to be, in reply-rate points, before it is
    # promoted and the other arm retired (LR-16).
    variant_min_lift: float = DEFAULT_VARIANT_MIN_LIFT
    # storage
    db_path: str = "localreach.db"
    outbox_dir: str = "./outbox"
    # behaviour
    ai_base_url: str = ""
    ai_model: str = ""
    ai_api_key: str = ""
    worker_limit: int = 25
    worker_interval_s: int = 60
    log_level: str = "INFO"
    generated_dev_secret: bool = field(default=False)
    # discovery providers. Every one of these is optional: Reach boots and runs
    # with a provider disabled and says so on the run record, rather than
    # pretending a source it cannot reach returned nothing.
    google_places_api_key: str = ""
    osm_overpass_url: str = "https://overpass-api.de/api/interpreter"
    discovery_user_agent: str = "Reach/1.2 (prospect research; contact: ops@cyberalsolutions.com)"
    discovery_contact_email: str = "ops@cyberalsolutions.com"
    search_api_key: str = ""          # Brave Search API, used for buying-signal evidence
    max_discovery_queries: int = 24   # hard ceiling per campaign run, so one run cannot burn a provider budget
    # enrichment providers. Same rule as discovery: nothing paid is on until an
    # operator names it in ENRICHMENT_PROVIDERS. The built-in website extractor
    # is keyless and defaults on; everything else defaults off and says
    # `not_enabled` rather than reporting an empty result.
    enrichment_providers: tuple[str, ...] = ()

    @property
    def production(self) -> bool:
        return self.env.lower() in {"prod", "production"}


def load() -> Settings:
    """Read env once; invent a dev-only secret so tests never need one."""
    unsub = _s("UNSUB_SECRET")
    generated = False
    if not unsub:
        # Random per-process: makes dev safe, and makes any production
        # misconfiguration loudly wrong instead of silently weak.
        unsub = secrets.token_hex(32)
        generated = True

    return Settings(
        env=_s("APP_ENV", "development"),
        dry_run=_b("DRY_RUN", default=True),
        public_base_url=_s("PUBLIC_BASE_URL", "http://localhost:8000").rstrip("/"),
        api_token=_s("API_TOKEN"),
        mailgun_domain=_s("MAILGUN_DOMAIN"),
        mailgun_api_key=_s("MAILGUN_API_KEY"),
        mailgun_api_base=_s("MAILGUN_API_BASE", "https://api.mailgun.net/v3").rstrip("/"),
        mailgun_sender=_s("MAILGUN_SENDER"),
        mailgun_sender_name=_s("MAILGUN_SENDER_NAME", "Cyberal Solutions"),
        mailgun_reply_to=_s("MAILGUN_REPLY_TO"),
        mailgun_signing_key=_s("MAILGUN_SIGNING_KEY"),
        mailgun_webhook_tolerance_s=_i("MAILGUN_WEBHOOK_TOLERANCE_S", 900),
        reply_forward_to=_s("REPLY_FORWARD_TO"),
        booking_url=_s("BOOKING_URL").rstrip("/"),
        unsub_secret=unsub,
        allow_role_addresses=_b("ALLOW_ROLE_ADDRESSES"),
        send_tz=_s("SEND_TZ", "America/New_York"),
        send_ramp=_ramp("SEND_RAMP", DEFAULT_SEND_RAMP),
        deliverability_window_days=max(_i("DELIVERABILITY_WINDOW_DAYS", DEFAULT_DELIVERABILITY_WINDOW_DAYS), 1),
        bounce_pause_rate=_ratio("BOUNCE_PAUSE_RATE", DEFAULT_BOUNCE_PAUSE_RATE),
        bounce_pause_min_volume=max(_i("BOUNCE_PAUSE_MIN_VOLUME", DEFAULT_BOUNCE_PAUSE_MIN_VOLUME), 1),
        complaint_pause_rate=_ratio("COMPLAINT_PAUSE_RATE", DEFAULT_COMPLAINT_PAUSE_RATE),
        complaint_pause_min_volume=max(_i("COMPLAINT_PAUSE_MIN_VOLUME", DEFAULT_COMPLAINT_PAUSE_MIN_VOLUME), 1),
        variant_sample_floor=max(_i("VARIANT_SAMPLE_FLOOR", DEFAULT_VARIANT_SAMPLE_FLOOR), 1),
        variant_min_lift=_ratio("VARIANT_MIN_LIFT", DEFAULT_VARIANT_MIN_LIFT),
        db_path=_s("LOCALREACH_DB", str(Path(__file__).resolve().parent.parent / "localreach.db")),
        outbox_dir=_s("OUTBOX_DIR", "./outbox"),
        ai_base_url=_s("AI_BASE_URL"),
        ai_model=_s("AI_MODEL"),
        ai_api_key=_s("AI_API_KEY", "ollama"),
        worker_limit=_i("WORKER_LIMIT", 25),
        worker_interval_s=_i("WORKER_INTERVAL_S", 60),
        log_level=_s("LOG_LEVEL", "INFO").upper(),
        generated_dev_secret=generated,
        google_places_api_key=_s("GOOGLE_PLACES_API_KEY"),
        osm_overpass_url=_s("OSM_OVERPASS_URL", "https://overpass-api.de/api/interpreter"),
        discovery_user_agent=_s("DISCOVERY_USER_AGENT", "Reach/1.2 (prospect research; contact: ops@cyberalsolutions.com)"),
        discovery_contact_email=_s("DISCOVERY_CONTACT_EMAIL", "ops@cyberalsolutions.com"),
        search_api_key=_s("SEARCH_API_KEY"),
        max_discovery_queries=_i("MAX_DISCOVERY_QUERIES", 24),
        enrichment_providers=_csv("ENRICHMENT_PROVIDERS"),
    )


class ConfigError(RuntimeError):
    pass


_CACHED: Settings | None = None


def get_settings() -> Settings:
    """Process-wide settings, loaded once, so every module agrees on secrets."""
    global _CACHED
    if _CACHED is None:
        _CACHED = load()
    return _CACHED


def reset_settings_cache() -> None:
    global _CACHED
    _CACHED = None


def _pool_domains() -> set[str] | None:
    """Domains the sending pool can actually draw from, or None if unknowable.

    Called before `init_db()` has necessarily created the table (startup order),
    so a fresh volume can look like an empty pool. Returning None keeps the
    caller strict — only MAILGUN_DOMAIN is allowed — because a pool we cannot
    read must never be mistaken for a pool that licenses more senders.
    """
    from .db import connect  # local: db imports config

    try:
        conn = connect()
        try:
            return {
                (r[0] or "").strip().lower()
                for r in conn.execute(
                    "SELECT domain FROM sending_domains WHERE lower(status) = 'enabled'"
                )
                if (r[0] or "").strip()
            }
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - schema not applied yet / disk busy
        return None


def validate(s: Settings) -> list[str]:
    """Return fatal problems. Called at startup in production only."""
    problems: list[str] = []

    if not s.api_token:
        problems.append("API_TOKEN is empty — the API would be world-writable")
    elif len(s.api_token) < 24:
        problems.append("API_TOKEN is shorter than 24 chars — use `openssl rand -hex 32`")

    if s.generated_dev_secret:
        problems.append("UNSUB_SECRET is unset — unsubscribe links would break on restart")
    if len(s.unsub_secret) < 32:
        problems.append("UNSUB_SECRET is shorter than 32 chars — use `openssl rand -hex 32`")

    if not s.public_base_url.startswith("https://"):
        problems.append(f"PUBLIC_BASE_URL must be https in production (got {s.public_base_url!r})")

    if not s.dry_run:
        if not s.mailgun_domain:
            problems.append("MAILGUN_DOMAIN is empty but DRY_RUN=0")
        if not s.mailgun_api_key:
            problems.append("MAILGUN_API_KEY is empty but DRY_RUN=0")
        if not s.mailgun_sender:
            problems.append("MAILGUN_SENDER is empty but DRY_RUN=0")
        if s.mailgun_sender and s.mailgun_domain:
            dom = s.mailgun_sender.rsplit("@", 1)[-1].lower()
            # A pooled domain is authenticated too: the refusal is about sending
            # from a domain Mailgun has not verified, not about the pool. If the
            # pool cannot be read (startup order, no table yet) `allowed` is just
            # MAILGUN_DOMAIN — the original, strict check. An unreadable pool must
            # never widen the set of domains we are willing to send from.
            allowed = {s.mailgun_domain.lower()} | (_pool_domains() or set())
            if dom not in allowed:
                problems.append(
                    f"MAILGUN_SENDER domain ({dom}) is not the authenticated Mailgun "
                    f"domain ({', '.join(sorted(allowed))}) — Mailgun will reject the send"
                )
        if not s.mailgun_signing_key:
            problems.append(
                "MAILGUN_SIGNING_KEY is empty but DRY_RUN=0 — webhooks would be "
                "unauthenticated (anyone could forge a bounce or an unsubscribe)"
            )

    return problems
