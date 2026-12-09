"""Provider abstraction for prospect discovery.

The application asks *the registry* for candidates; it never imports a specific
provider into a route or a campaign loop. Adding Yelp, Apollo or a licensed
directory later means adding one module here and one line in `registry.py`.

Every candidate carries provenance from the moment it is created - `source`,
`source_ref`, `license_note` - because `businesses` requires it and because
"where did this company come from" is the first question an operator asks when
a prospect looks wrong.
"""

from __future__ import annotations

import re
import sqlite3
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, Iterable

from ..config import get_settings

_TLDS = {"com", "net", "org", "us", "co", "io", "biz", "info", "ai", "dev", "app", "cloud", "tech", "solutions"}
_SOCIAL = {"facebook.com", "instagram.com", "linkedin.com", "twitter.com", "x.com", "youtube.com",
           "yelp.com", "google.com", "tiktok.com", "pinterest.com", "nextdoor.com"}


class SourceUnavailable(RuntimeError):
    """Provider cannot be used right now (no key, or refusing to answer)."""


@dataclass
class Candidate:
    """One business as a provider described it. Not yet a database row."""

    name: str
    source: str
    source_ref: str = ""
    category: str = ""
    category_group: str = ""
    address1: str = ""
    city: str = ""
    state: str = ""
    postal_code: str = ""
    country: str = "US"
    latitude: float | None = None
    longitude: float | None = None
    phone: str = ""
    website: str = ""
    domain: str = ""
    rating: float | None = None
    review_count: int = 0
    license_note: str = ""
    provider_types: list[str] = field(default_factory=list)
    raw: dict = field(default_factory=dict)

    def as_row(self) -> dict:
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        return {
            "name": clean_name(self.name)[:200],
            "category": self.category or None,
            "category_group": self.category_group or None,
            "address1": self.address1 or None,
            "city": self.city or None,
            "state": (self.state or "").upper()[:2] or None,
            "postal_code": self.postal_code or None,
            "country": (self.country or "US").upper()[:2],
            "latitude": self.latitude,
            "longitude": self.longitude,
            "phone": normalize_phone(self.phone),
            "website": self.website or None,
            "domain": self.domain or domain_from_website(self.website),
            "rating": self.rating,
            "review_count": int(self.review_count or 0),
            "source": self.source,
            "source_ref": self.source_ref or None,
            "fetched_at": now,
            "license_note": self.license_note or None,
            "created_at": now,
            "updated_at": now,
        }


@dataclass
class SearchContext:
    """Everything a provider needs to answer one campaign query."""

    conn: sqlite3.Connection
    scope: dict
    categories: list[str] = field(default_factory=list)
    limit: int = 50
    keywords: list[str] = field(default_factory=list)
    depth: str = "standard"          # quick | standard | deep
    progress: Callable[[str, int], None] | None = None
    deadline_s: float | None = None  # wall clock for this provider call

    def tick(self, note: str, pct: int = -1) -> None:
        if self.progress:
            try:
                self.progress(note, pct)
            except Exception:
                pass

    def remaining(self) -> int:
        if self.deadline_s is None:
            return self.limit
        return max(0, int(self.deadline_s - time.time()))


@dataclass
class SearchResult:
    candidates: list[Candidate] = field(default_factory=list)
    queries: int = 0
    returned: int = 0
    requests: int = 0
    limitations: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


class Source:
    """Base class. Subclasses set `name` and implement `configured` + `search`."""

    name = "source"
    label = "Source"

    def configured(self) -> bool:
        return True

    def why_unavailable(self) -> str:
        return f"{self.label} is not configured"

    def search(self, ctx: SearchContext) -> SearchResult:
        raise NotImplementedError


# --------------------------------------------------------------------------- #
# enrichment
#
# The enrichment side needs the same guarantee as discovery: an operator must
# be able to tell "this provider is off" from "this provider looked and found
# nothing". Same shape, one difference - an enrichment pass can be partially
# successful, so the widest result wins instead of the first one.
# --------------------------------------------------------------------------- #
class EnrichmentUnavailable(RuntimeError):
    """Provider cannot enrich right now (disabled, unconfigured, refusing)."""


@dataclass
class EnrichContext:
    """One business to enrich. `fetch` is injectable so tests run offline."""

    website: str
    kinds: tuple[str, ...] = ("email", "phone")
    fetch: Callable[[str], object] | None = None

    def wants(self, kind: str) -> bool:
        return kind in self.kinds


@dataclass
class EnrichResult:
    emails: list[dict] = field(default_factory=list)
    phones: list[dict] = field(default_factory=list)
    owner: dict = field(default_factory=dict)
    site_url: str = ""
    reason: str = "not_found"          # found | not_found
    detail: str = ""
    requests: int = 0
    limitations: list[str] = field(default_factory=list)

    @property
    def found(self) -> bool:
        return bool(self.emails or self.phones or self.owner)


class EnrichProvider:
    """Base class. Mirrors `Source`: opt-in, explicit configuration, and an
    unavailable provider reports why instead of returning an empty result."""

    name = "provider"
    label = "Provider"
    keyless = False
    default_enabled = False

    def opted_in(self) -> bool:
        return self.name in get_settings().enrichment_providers

    def enabled(self) -> bool:
        return bool(self.default_enabled or self.opted_in())

    def configured(self) -> bool:
        return True

    def why_unavailable(self) -> str:
        return f"{self.label} is not configured"

    def unavailable_reason(self) -> str:
        if not self.enabled():
            return "not_enabled"
        if not self.configured():
            return self.why_unavailable()
        return ""

    def available(self) -> bool:
        return not self.unavailable_reason()

    def enrich(self, ctx: EnrichContext) -> EnrichResult:
        raise NotImplementedError


def clean_name(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "")).strip(" ,;-")


def normalize_phone(raw: str) -> str | None:
    """US-shaped numbers to E.164; anything else kept only if it looks real."""
    digits = re.sub(r"[^0-9]", "", raw or "")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) == 10 and digits[0] in "23456789":
        return f"+1{digits}"
    if 8 <= len(digits) <= 15:
        return f"+{digits}"
    return None


def domain_from_website(url: str) -> str:
    """Bare registrable-ish domain, or '' when the string is not a website.

    Rejects social/directory hosts on purpose: a Facebook page is not a
    company's domain, and treating it as one makes two different businesses
    collide in the dedupe index.
    """
    if not url:
        return ""
    raw = url.strip()
    if not raw:
        return ""
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", raw):
        raw = "http://" + raw
    try:
        host = (urllib.parse.urlparse(raw).hostname or "").lower()
    except Exception:
        return ""
    host = host[4:] if host.startswith("www.") else host
    if "." not in host or " " in host:
        return ""
    tld = host.rsplit(".", 1)[-1]
    if tld not in _TLDS and not re.fullmatch(r"[a-z]{2}", tld):
        return ""
    for social in _SOCIAL:
        if host == social or host.endswith("." + social):
            return ""
    return host


def http_get(url: str, *, data: bytes | None = None, headers: dict | None = None,
             timeout: int = 20) -> tuple[int, bytes]:
    hdrs = {"User-Agent": get_settings().discovery_user_agent, "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:  # type: ignore[attr-defined]
        return e.code, e.read() if hasattr(e, "read") else b""
    except Exception as e:
        raise SourceUnavailable(f"{type(e).__name__}: {e}") from e


def pick_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value if v]
    return []


def centroid_of(coords: Iterable[tuple[float, float]]) -> tuple[float, float] | None:
    pts = [c for c in coords if c and c[0] is not None and c[1] is not None]
    if not pts:
        return None
    return (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))
