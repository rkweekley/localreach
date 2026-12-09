"""Find a business's own email address on its own website (LR-02).

Discovery gives us prospects with a name and often a website, but almost none
with an email, and outreach cannot start without one. Buying a list, or
guessing `firstname@domain`, is how an outreach system starts sending mail that
bounces or lands on a stranger's desk; both are exactly what this project's
compliance gate exists to prevent. So the only address we accept is one the
business itself printed on a page we fetched.

The rules this module holds itself to:

1. **Evidence or nothing.** Every address carries the `source_url` of the page
   it appeared on and the snippet that matched, so a human can confirm it in
   ten seconds. No address is ever constructed from a name and a domain.
2. **Only addresses a business would actually read.** `mailto:` links,
   visible page text, and addresses obfuscated as `info [at] site [dot] com`
   are all fair game. Image filenames (`sprite@2x.png`), analytics/CDN hosts
   (`...@sentry.io`, `...@wixpress.com`) and `noreply@`/`example.com` dead
   ends are not.
3. **Role addresses are kept, and labelled.** `info@` and `contact@` are how
   most small businesses actually receive mail, so they are not thrown away,
   but they are flagged with the same `role_address` name `app.compliance`
   uses, so the sending layer can treat them differently.
4. **A broken site is a fact, not an exception.** Fetching reuses
   `app.audit.fetch` (same UA, 8s timeout, 400k-character cap on the parsed
   body) and a timeout yields an empty `not_found` result; a site being down
   must never fail the caller.

`find_email` is pure over already-fetched HTML so the extraction rules can be
tested without a network; `find_email_on_site` is the fetch wrapper the API
uses.
"""
from __future__ import annotations

import re
from typing import Callable
from urllib.parse import unquote

from . import audit
from .compliance import is_role_address

# A candidate address in page text or an attribute. The local part may not
# start inside a longer token (`logo@2x` style filenames are caught by the
# extension filter below), and the TLD must be alphabetic so version strings
# such as `pkg@1.0.0` never look like mailboxes.
_EMAIL_RE = re.compile(
    r"(?<![\w.+-])"
    r"([A-Za-z0-9][A-Za-z0-9._%+-]{0,63})@"
    r"((?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,24})"
)

# `href="mailto:info@acme.com?subject=Quote"` — not every mailto is a bare
# address, so the query/fragment is stripped before validation.
_MAILTO_RE = re.compile(r"mailto:([^\"'<>\s]+)", re.I)

# Bracketed obfuscation only (`[at]`, `(at)`, `{at}`), not a bare word "at":
# "ask them at the counter dot com" is prose, not an address.
_AT_MARK = r"(?:\[at\]|\(at\)|\{at\})"
_DOT_MARK = r"(?:\[dot\]|\(dot\)|\{dot\})"
_OBFUSCATED_RE = re.compile(
    r"(?<![\w.+-])"
    r"([A-Za-z0-9][A-Za-z0-9._%+-]{0,63})"
    r"\s*" + _AT_MARK + r"\s*"
    r"((?:[A-Za-z0-9-]+\s*" + _DOT_MARK + r"\s*)+[A-Za-z]{2,24})",
    re.I,
)

# Extensions that show up in `foo@2x.png`-shaped asset URLs. A TLD is never
# one of these, so treating them as endings keeps images out of the ledger.
_ASSET_SUFFIXES = frozenset({
    "png", "jpg", "jpeg", "gif", "svg", "webp", "avif", "bmp", "ico", "tif",
    "tiff", "css", "js", "json", "xml", "woff", "woff2", "ttf", "eot", "otf",
    "mp4", "webm", "mp3", "pdf", "zip",
})

# Local parts no human answers. They are either machine mailboxes or explicit
# "do not reply" markers, so a prospect found through them is a dead end.
_DEAD_LOCAL = frozenset({
    "noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon",
    "postmaster", "abuse",
})

# Hosts that appear in page source but are never the business: documentation
# placeholders, analytics ingest endpoints, and website-builder CDNs.
_DEAD_DOMAINS = frozenset({
    "example.com", "example.org", "example.net",
    "domain.com", "yourdomain.com", "yoursite.com", "site.com",
    "email.com", "test.com",
    "sentry.io", "wixpress.com", "wix.com", "squarespace.com",
    "cloudflare.com", "googleusercontent.com", "gstatic.com", "schema.org",
})

_LOCAL_RE = re.compile(r"^[a-z0-9][a-z0-9._%+-]*$")
_DOMAIN_RE = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}$")


def _normalize(website: str) -> str:
    value = str(website or "").strip()
    if not value:
        return ""
    if not re.match(r"^https?://", value, re.I):
        value = "https://" + value.lstrip("/")
    return value


def _clean(candidate: str) -> str | None:
    """Return the normalised address, or None when it is not a mailbox we want.

    Validation, not reconstruction: the only edits are case-folding and
    trimming punctuation the regex may have swallowed. A rejected candidate is
    dropped, never repaired into something that looks plausible.
    """
    value = (candidate or "").strip().strip(".,;:()[]<>\"'").lower()
    if value.count("@") != 1:
        return None
    local, domain = value.split("@", 1)
    domain = domain.rstrip(".")
    if not local or not domain or "." not in domain:
        return None
    if len(local) > 64 or len(domain) > 253:
        return None
    if local.startswith(".") or local.endswith(".") or ".." in local:
        return None
    if not _LOCAL_RE.match(local) or not _DOMAIN_RE.match(domain):
        return None
    if local in _DEAD_LOCAL:
        return None
    tld = domain.rsplit(".", 1)[-1]
    if tld in _ASSET_SUFFIXES:
        return None
    for dead in _DEAD_DOMAINS:
        if domain == dead or domain.endswith("." + dead):
            return None
    return f"{local}@{domain}"


def _snippet(text: str, start: int, end: int, width: int = 60) -> str:
    """The matched text plus enough surrounding page copy to judge it.

    Markup is deliberately left in: a `mailto:` link lives inside its anchor
    tag, so stripping tags would delete the very evidence being cited.
    """
    around = text[max(0, start - width): end + width]
    return re.sub(r"\s+", " ", around).strip()[:240]


def _hits(html: str, pattern: re.Pattern, *, found_in: str) -> list[dict]:
    out: list[dict] = []
    for match in pattern.finditer(html):
        email = _clean(match.group(0))
        if email is None:
            continue
        out.append({
            "email": email,
            "snippet": _snippet(html, match.start(), match.end()),
            "found_in": found_in,
        })
    return out


def _collect(html: str, site_url: str) -> list[dict]:
    """Every candidate on the page, best evidence first, deduplicated."""
    out: list[dict] = []
    seen: set[str] = set()

    def add(address: str | None, snippet: str, found_in: str) -> None:
        if not address or address in seen:
            return
        seen.add(address)
        out.append({
            "email": address,
            "source_url": site_url,
            "snippet": snippet,
            "role_address": is_role_address(address),
            "found_in": found_in,
        })

    # 1. Explicit `mailto:` links. Strip the query string some sites append
    #    (`?subject=Quote`) and percent-encoded forms (`info%40acme.com`).
    for match in _MAILTO_RE.finditer(html or ""):
        raw = unquote(match.group(1)).split("?")[0].split("#")[0]
        add(_clean(raw), _snippet(html, match.start(), match.end()), "mailto")

    # 2. Addresses printed in page text / attributes.
    for item in _hits(html or "", _EMAIL_RE, found_in="text"):
        add(item["email"], item["snippet"], item["found_in"])

    # 3. `info [at] acme [dot] com` obfuscation. The evidence keeps the human
    #    form; the address is rebuilt from the same capture, not guessed.
    for match in _OBFUSCATED_RE.finditer(html or ""):
        local = match.group(1)
        domain = re.sub(_DOT_MARK, ".", match.group(2), flags=re.I)
        address = _clean(re.sub(r"\s+", "", f"{local}@{domain}"))
        add(address, _snippet(html, match.start(), match.end()), "obfuscated")

    return out


def find_email(html: str, site_url: str) -> dict:
    """Extract evidenced email candidates from one already-fetched page.

    Returns `{"emails": [...], "reason": "found"|"not_found", "site_url": ...}`.
    Each email is `{email, source_url, snippet, role_address, found_in}`.
    `site_url` is the page the HTML came from; the caller passes the *final*
    URL after redirects so the evidence link is the page a human will see.

    `mailto:` links win over plain text when both show the same address, because
    a link is an explicit invitation to write. Duplicates are collapsed by
    address; nothing is invented and an empty page yields `not_found`.
    """
    page_url = str(site_url or "").strip()
    emails = _collect(html or "", page_url)
    return {
        "emails": emails,
        "reason": "found" if emails else "not_found",
        "site_url": page_url,
        "detail": "" if emails else "no email address found on the page",
    }


def find_email_on_site(website: str, *, _fetch: Callable[[str], audit.Page] | None = None) -> dict:
    """Fetch a business's site and look for its email.

    Reuses `app.audit.fetch` (same UA, 8-second timeout, 400k-character body
    cap) and mirrors its https-then-http fallback: a small business with no
    certificate still publishes an address. Any transport failure — timeout,
    DNS, TLS, a raising fetcher — becomes `not_found` with a `detail`, never an
    exception, because one dead site must not stop an enrichment pass.
    """
    url = _normalize(website)
    if not url:
        return {"emails": [], "reason": "not_found", "site_url": "",
                "detail": "no website on file"}

    fetcher = _fetch or audit.fetch

    def _get(target: str) -> audit.Page:
        return fetcher(target)

    try:
        page = _get(url)
        if (page.error or page.status >= 400) and url.lower().startswith("https://"):
            try:
                alt = _get("http://" + url[len("https://"):])
            except Exception:  # noqa: BLE001 - a fallback that fails changes nothing
                alt = None
            if alt is not None and alt.error is None and alt.status < 400:
                page = alt
    except Exception as exc:  # noqa: BLE001 - timeout/dns/tls all mean "no page"
        return {"emails": [], "reason": "not_found", "site_url": url,
                "detail": f"{type(exc).__name__}: {exc}"}

    if page.error or page.status >= 400:
        return {"emails": [], "reason": "not_found",
                "site_url": page.url or url,
                "detail": page.error or f"home page returned HTTP {page.status}"}

    return find_email(page.text or "", page.url or url)
