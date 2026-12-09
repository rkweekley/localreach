"""Buying-signal collection.

A signal is only a signal when a stranger can check it. Every function here
returns dicts that satisfy the `lead_signals` contract:

    evidence    a verbatim quote, or the exact finding an audit produced
    source_url  where the operator can go and confirm it
    origin      fact | indicator | assessment

Nothing in this module guesses. If we cannot observe it, it is not returned,
and the campaign run records the check as "not performed" instead of scoring a
zero that reads like "needs nothing".

Depth controls cost:
    quick     provider data only (ratings, review volume, duplicates) - no HTTP
    standard  + one site check per prospect (HTTPS, reachability, mobile meta)
    deep      + search-provider evidence for hiring and expansion
"""

from __future__ import annotations

import json
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

UA = "Reach/1.2 (prospect research; contact: ops@cyberalsolutions.com)"

JOB_BOARDS = (
    "indeed.com", "linkedin.com", "ziprecruiter.com", "glassdoor.com", "monster.com",
    "simplyhired.com", "careerbuilder.com", "jobs.google.com",
)

# Findings are weighted by how directly they point at a need, not by how easy
# they were to collect. A dead site is worth more than a busy review count.
WEIGHT = {
    "no_website": 0.8,
    "no_https": 1.0,
    "dead_site": 1.2,
    "no_mobile_meta": 0.6,
    "review_volume": 1.0,
    "multi_location": 1.3,
    "hiring": 1.2,
    "expansion": 1.4,
}


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _sig(kind: str, title: str, evidence: str, source_url: str, *,
         detail: str = "", origin: str = "fact", confidence: str = "medium",
         weight: float | None = None) -> dict:
    return {"kind": kind, "title": title, "detail": detail, "evidence": evidence,
            "source_url": source_url, "origin": origin, "confidence": confidence,
            "weight": WEIGHT.get(kind, 1.0) if weight is None else weight,
            "observed_at": _now()}


def _fetch(url: str, timeout: float = 8.0) -> tuple[int, str, bytes, str] | None:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html"})
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            body = r.read(120_000)
            ctype = r.headers.get("content-type", "")
            if "html" not in ctype.lower() and "text" not in ctype.lower():
                return r.status, r.geturl(), b"", ctype
            return r.status, r.geturl(), body, ctype
    except urllib.error.HTTPError as e:
        return e.code, url, b"", ""
    except urllib.error.URLError as e:
        if isinstance(getattr(e, "reason", None), ssl.SSLError):
            return 0, url, b"ssl", ""
        return -1, url, b"", ""
    except Exception:
        return -1, url, b"", ""


def site_signals(business: dict, *, deep: bool = False) -> tuple[list[dict], str]:
    """One HTTP probe of the prospect's own homepage.

    Returns (signals, note). `note` is "" when the check ran, or the reason it
    did not - the run record shows it so a missing signal is never mistaken for
    a clean site.
    """
    site = (business.get("website") or "").strip()
    if not site:
        return [_sig("no_website", "No website published",
                     f"no website listed for this business in its {business.get('source') or 'source'} record",
                     f"https://www.openstreetmap.org/{(business.get('source_ref') or '')}",
                     detail="A business with no site often has no internal IT function yet.",
                     origin="fact", confidence="high", weight=WEIGHT["no_website"])], ""

    if not site.lower().startswith(("http://", "https://")):
        site = "https://" + site
    host = urllib.parse.urlsplit(site).hostname or ""
    if not host:
        return [], "website value could not be parsed"

    out: list[dict] = []

    # HTTPS first: a plain-HTTP site is both a security finding and a buying signal.
    https_status, https_url, https_body, _ = _fetch(f"https://{host}/") or (0, "", b"", "")
    if https_body == b"ssl":
        out.append(_sig("no_https", "Website does not serve HTTPS",
                        f"TLS handshake to https://{host}/ failed",
                        f"https://{host}/",
                        detail="Browsers flag the site as not secure; customer trust and lead capture suffer.",
                        origin="fact", confidence="high"))
        plain = _fetch(f"http://{host}/")
        if plain and plain[0] == 200 and plain[1].startswith("http://"):
            out.append(_sig("no_https", "Serves pages over plain HTTP",
                            "http:// homepage answered 200 and was not redirected to https://",
                            f"http://{host}/", origin="fact", confidence="high",
                            weight=WEIGHT["no_https"]))
    elif https_status in (-1, 0):
        out.append(_sig("dead_site", "Website did not respond",
                        f"no response from https://{host}/ to an automated request",
                        f"https://{host}/",
                        detail="Could be an outage, a WAF blocking non-browser clients, or a lapsed domain - verify before citing.",
                        origin="indicator", confidence="low", weight=WEIGHT["dead_site"] * 0.5))
    elif https_status and https_status >= 400:
        out.append(_sig("dead_site", f"Homepage returned HTTP {https_status}",
                        f"https://{host}/ answered HTTP {https_status}",
                        f"https://{host}/", origin="fact", confidence="high"))

    if deep and https_body and https_body != b"ssl":
        html = https_body.decode("utf-8", "replace")
        head = html[:20000].lower()
        if "<meta" not in head or "viewport" not in head:
            out.append(_sig("no_mobile_meta", "No mobile viewport tag",
                            "homepage <head> has no viewport meta tag",
                            https_url or f"https://{host}/",
                            detail="Older or unmaintained sites render poorly on phones.",
                            origin="fact", confidence="high"))
        if re.search(r"<form[^>]*(login|signin|password)", head) and https_body != b"ssl" and "no_https" not in {s["kind"] for s in out}:
            pass  # login form over HTTPS is fine; nothing to report
    return out, ""


def review_signals(business: dict) -> list[dict]:
    """Review volume as a size proxy - provider data only, no new requests."""
    n = int(business.get("review_count") or 0)
    rating = business.get("rating")
    if n < 20:
        return []
    if (business.get("source") or "") != "places":
        return []
    url = (f"https://www.google.com/maps/place/?q=place_id:{business.get('source_ref')}"
           if business.get("source_ref") else (business.get("website") or ""))
    if not url:
        return []
    return [_sig("review_volume", f"{n} public reviews",
                 f"Google Places record reports rating {rating or 'n/a'} from {n} reviews",
                 url,
                 detail="Established, actively patronised business - capacity to pay for services.",
                 origin="fact", confidence="high",
                 weight=WEIGHT["review_volume"] * (1.0 if n >= 100 else 0.7))]


def multi_location_signals(businesses: list[dict]) -> dict[str, list[dict]]:
    """Same brand domain at several addresses inside one search area."""
    by_domain: dict[str, list[dict]] = {}
    for b in businesses:
        d = (b.get("domain") or "").strip().lower()
        if d and d not in ("facebook.com", "yelp.com"):
            by_domain.setdefault(d, []).append(b)
    out: dict[str, list[dict]] = {}
    for domain, group in by_domain.items():
        if len(group) < 2:
            continue
        places = {f"{g.get('city')}, {g.get('state')}" for g in group if g.get("city")}
        if len(places) < 2:
            continue  # one address, several listings: not a multi-site operator
        for g in group:
            out.setdefault(g["id"], []).append(_sig(
                "multi_location", f"Operates at least {len(places)} locations",
                f"the same domain {domain} appears at {len(places)} addresses in this search area: "
                + ", ".join(sorted(places)[:5]),
                f"https://{domain}/",
                detail="Multi-site operators usually need centralised, contracted services.",
                origin="fact", confidence="high", weight=WEIGHT["multi_location"]))

    return out


def _search(query: str, key: str, timeout: float = 10.0) -> list[dict]:
    url = "https://api.search.brave.com/res/v1/web/search?" + urllib.parse.urlencode({"q": query, "count": 5})
    req = urllib.request.Request(url, headers={"Accept": "application/json",
                                               "X-Subscription-Token": key,
                                               "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            payload = json.loads(r.read(200_000))
    except Exception:
        return []
    if not isinstance(payload, dict):
        return []
    web = payload.get("web")
    if not isinstance(web, dict):
        return []
    results = web.get("results")
    return results if isinstance(results, list) else []


def search_signals(business: dict, *, key: str, budget: list[int]) -> tuple[list[dict], str]:
    """Hiring / expansion evidence from a search provider.

    Only quotes what a result actually says, and only when the result belongs to
    the company itself or to a recognisable job board.
    """
    if not key:
        return [], "no search provider configured (SEARCH_API_KEY) - hiring and expansion were not checked"
    if budget[0] <= 0:
        return [], "search-provider budget for this run was exhausted before this prospect"
    name = (business.get("name") or "").strip()
    if not name:
        return [], "no business name to search on"
    where = " ".join(x for x in [business.get("city"), business.get("state")] if x)
    domain = (business.get("domain") or "").lower()
    out: list[dict] = []
    checks = (
        ("hiring", f'"{name}" {where} ("now hiring" OR "job opening" OR "we are hiring")', WEIGHT["hiring"]),
        ("expansion", f'"{name}" {where} ("new location" OR "now open" OR "coming soon" OR acquired)', WEIGHT["expansion"]),
    )
    for kind, query, weight in checks:
        if budget[0] <= 0:
            break
        budget[0] -= 1
        for r in _search(query, key):
            link = (r.get("url") or "").strip()
            if not link:
                continue
            host = urllib.parse.urlsplit(link).hostname or ""
            trusted = (domain and host.endswith(domain)) or any(host.endswith(j) for j in JOB_BOARDS)
            if not trusted:
                continue
            quote = (r.get("description") or "").strip()
            if not quote:
                continue
            if kind == "hiring" and not re.search(r"hiring|job|career|apply|position", quote + " " + (r.get("title") or ""), re.I):
                continue
            if kind == "expansion" and not re.search(r"new location|now open|coming soon|expand|acquired|second|third", quote + " " + (r.get("title") or ""), re.I):
                continue
            out.append(_sig(kind, (r.get("title") or kind).strip()[:120],
                            quote[:400], link,
                            detail="Public posting that indicates current growth or an unmet operational need.",
                            origin="indicator", confidence="medium", weight=weight))
            break
    return out, ""


def collect(conn, business: dict, *, depth: str = "standard", siblings: list[dict] | None = None,
            search_key: str = "", budget: list[int] | None = None) -> tuple[list[dict], list[str]]:
    """All signals for one prospect. Returns (signals, notes)."""
    depth = (depth or "standard").lower()
    notes: list[str] = []
    signals: list[dict] = []

    signals.extend(review_signals(business))
    if siblings:
        signals.extend(multi_location_signals(siblings).get(business.get("id"), []))

    if depth in ("standard", "deep"):
        got, note = site_signals(business, deep=(depth == "deep"))
        signals.extend(got)
        if note:
            notes.append(note)
    else:
        notes.append("quick depth: website not audited")

    if depth == "deep":
        got, note = search_signals(business, key=search_key, budget=budget if budget is not None else [0])
        signals.extend(got)
        if note:
            notes.append(note)

    # Dedupe on (kind, evidence) - providers can repeat themselves across tiles.
    seen = set()
    unique = []
    for s in signals:
        k = (s["kind"], s["evidence"][:120])
        if k in seen:
            continue
        seen.add(k)
        unique.append(s)
    return unique, notes
