"""Find a business's own contact facts on its own website: an email address
(LR-02), a phone number and the owner's name (LR-03).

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

from . import audit, db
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


# --- phones and the owner's name (LR-03) ----------------------------------
#
# LR-02 answered "how do we email them". A call step asks a stricter question:
# what number does a human dial, and is the name next to it a person who can
# say yes? That adds two failure modes an address never had - digits that are
# not a phone number at all (a date, a price, an order id) and a name that
# belongs to nobody (the company's own name read as a founder, or a surname
# invented from a domain). Same rule as the address: evidence or nothing.

# `tel:` is the only unambiguous phone markup on the web, and a link is an
# explicit invitation to call. The value stops at the first character that
# cannot be part of a dialable number so a trailing quote or `">Call us` never
# lands in the digits.
_TEL_RE = re.compile(r"tel:\s*([+]?\d[\d().\-\s]{4,22}\d)", re.I)

# A number printed in page copy. Deliberately permissive - `_e164` is the gate
# that decides whether these digits are a phone number or a coincidence.
_PHONE_RE = re.compile(r"[+]?\d[\d().\-\s]{5,20}\d")

# Numbers that are not phone numbers have a reason to be there. Kept to a tight
# window on purpose: a page that prints a price in the footer still gets its
# header phone captured.
_NOT_PHONE_NEAR = (
    "price", "pricing", "usd", "order", "invoice", "sku", "tracking",
    "subtotal", "total", "coupon", "discount", "copyright", "©", "&copy",
)
_DATE_RE = re.compile(r"\b\d{1,4}[/.-]\d{1,2}[/.-]\d{2,4}\b")

# Code, not copy: a number in a tracking script is not a number a business
# answers on.
_NOSCRIPT_RE = re.compile(r"<(script|style|noscript)\b[^>]*>.*?</\1\s*>", re.I | re.S)


def _digits(raw: str) -> str:
    return re.sub(r"\D", "", raw or "")


def _e164(raw: str) -> str | None:
    """`+1NXXNXXXXXX`, or None when the digits cannot be a US number.

    These are the NANP rules that catch the real false positives, not exotic
    ones: both the area code and the exchange start with 2-9, `N11` codes
    (411, 911, 211) are services rather than places, and 555-0100..555-0199 is
    reserved for fiction. Anything that is not ten digits after an optional
    country `1` is not a US phone number, so prices, zip+4 codes and order ids
    of another length never reach the ledger.
    """
    digits = _digits(raw)
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) != 10:
        return None
    area, exchange, line = digits[:3], digits[3:6], digits[6:]
    if area[0] not in "23456789" or exchange[0] not in "23456789":
        return None
    if area[1:] == "11":
        return None
    if exchange == "555" and 100 <= int(line) <= 199:
        return None
    return f"+1{area}{exchange}{line}"


def _reads_as_phone(text: str, start: int, end: int) -> bool:
    """False when the digits are visibly something other than a phone number."""
    if start and text[start - 1].isdigit():
        return False
    if end < len(text) and text[end].isdigit():
        return False
    before = text[max(0, start - 18):start].lower()
    after = text[end:end + 12].lower()
    if "$" in before or "%" in after:
        return False
    near = f"{before} {after}"
    return not any(word in near for word in _NOT_PHONE_NEAR)


def find_phones(html: str, site_url: str) -> dict:
    """Every phone number the page actually prints, with the page as evidence.

    `tel:` links win over plain text when both show the same number, because a
    link is an explicit invitation to call. Duplicates collapse by E.164 value;
    a page that prints nothing dialable yields `not_found` and no numbers at
    all, because a blank column is a fact and a guessed number is a liability.
    """
    page_url = str(site_url or "").strip()
    text = _NOSCRIPT_RE.sub(" ", html or "")
    dates = [(m.start(), m.end()) for m in _DATE_RE.finditer(text)]
    phones: list[dict] = []
    seen: set[str] = set()

    def add(raw: str, start: int, end: int, found_in: str) -> None:
        number = _e164(raw)
        if number is None or number in seen:
            return
        if any(start < d_end and d_start < end for d_start, d_end in dates):
            return
        seen.add(number)
        phones.append({
            "phone": number,
            "source_url": page_url,
            "snippet": _snippet(text, start, end),
            "found_in": found_in,
        })

    for match in _TEL_RE.finditer(text):
        add(match.group(1), match.start(1), match.end(1), "tel_link")

    for match in _PHONE_RE.finditer(text):
        if _reads_as_phone(text, match.start(), match.end()):
            add(match.group(0), match.start(), match.end(), "text")

    return {
        "phones": phones,
        "reason": "found" if phones else "not_found",
        "site_url": page_url,
        "detail": "" if phones else "no phone number found on the page",
    }


# --- the person, not the company ------------------------------------------
#
# "Owner" alone proves nothing: "owner of Ridgeline Excavating" names a role, and
# "Ridgeline Excavating" is a company. A candidate is accepted only when the
# sentence pairs an explicit owner/founder word with a personal name, and the
# sentence itself is returned as the evidence a human will read.

_OWNER_ROLE = {
    "owner": "owner",
    "proprietor": "owner",
    "president": "president",
    "founder": "founder",
    "co-founder": "founder",
    "cofounder": "founder",
}
_OWNER_RE = re.compile(r"\b(owner|proprietor|president|co-?founder|founder)\b", re.I)
_FOUNDED_BY_RE = re.compile(r"\b(founded|started|owned|operated|run|managed)\b[^.]{0,20}?\bby\b", re.I)

# Two or three capitalised tokens: "TJ Flowers", "Rick Ross", "Ana M. Ruiz".
_NAME_CORE = (
    r"[A-Z][A-Za-z'’.-]{1,19}(?:\s+[A-Z]\.)?(?:\s+[A-Z][A-Za-z'’.-]{1,19}){1,2}"
)
_NAME_END_RE = re.compile(_NAME_CORE + r"\s*$")
_NAME_START_RE = re.compile(_NAME_CORE)

# Words that make a capitalised run a company rather than a person.
_BUSINESS_WORDS = frozenset({
    "llc", "inc", "co", "corp", "company", "corporation", "excavating",
    "excavation", "construction", "contracting", "roofing", "plumbing",
    "electric", "electrical", "landscaping", "concrete", "builders", "group",
    "associates", "supply", "store", "shop", "farm", "auto", "realty",
    "insurance", "agency", "solutions", "systems", "services",
})

_CLAUSE_SPLIT_RE = re.compile(
    r"\b(?:is|was|serves as|serving as|works as|runs|owns|by|and|of)\b|[,;:()]"
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\s+[|•]\s+|\s+[–—]\s+")


def _accept_name(candidate: str) -> str | None:
    words = [w for w in re.split(r"\s+", candidate.strip()) if w]
    if len(words) < 2:
        return None
    if any(w.strip(".,'’-").lower() in _BUSINESS_WORDS for w in words):
        return None
    return " ".join(words).strip(",;: ")


def _name_before(sentence: str, index: int) -> str | None:
    """The person named just before the role word, if there is one."""
    pieces = _CLAUSE_SPLIT_RE.split(sentence[:index])
    for piece in reversed(pieces):
        match = _NAME_END_RE.search(piece.strip())
        if match:
            name = _accept_name(match.group(0))
            if name:
                return name
    return None


def _name_after(sentence: str, index: int) -> str | None:
    """The person named just after the role word, if there is one."""
    after = re.sub(r"^[\s:,\-–—]*", "", sentence[index:])
    after = re.sub(r"^(?:the|our|its|a|an)\s+", "", after, flags=re.I)
    match = _NAME_START_RE.match(after)
    if not match:
        return None
    return _accept_name(match.group(0))


def find_owner_name(html: str) -> dict:
    """The owner or founder named in the page's own words, with the sentence.

    Only explicit phrasing counts: a role word (`owner`, `founder`, ...) or a
    byline verb (`founded by`, `owned and operated by`). A domain name never
    enters this function, so no name can be inferred from one.
    """
    text = re.sub(r"\s+", " ", _NOSCRIPT_RE.sub(" ", html or ""))

    for sentence in _SENTENCE_SPLIT_RE.split(text):
        sentence = sentence.strip()
        if not sentence:
            continue
        evidence = sentence[:240]
        for match in _OWNER_RE.finditer(sentence):
            role = _OWNER_ROLE[match.group(1).lower().replace("cofounder", "co-founder")]
            name = _name_before(sentence, match.start()) or _name_after(sentence, match.end())
            if name:
                return {"name": name, "role": role, "evidence": evidence,
                        "reason": "found", "detail": ""}
        for match in _FOUNDED_BY_RE.finditer(sentence):
            role = "founder" if match.group(1).lower() in {"founded", "started"} else "owner"
            name = _name_after(sentence, match.end())
            if name:
                return {"name": name, "role": role, "evidence": evidence,
                        "reason": "found", "detail": ""}

    return {"name": None, "role": None, "evidence": "", "reason": "not_found",
            "detail": "no owner or founder statement on the page"}


# --- fetch once, then write through the LR-01 ledger -----------------------
#
# The ledger records one source per contact, so the source stored here is the
# method that produced the phone (`tel_link` / `website_text`) and `source_url`
# is the page that printed it. When a page yields only a name, the source says
# so (`owner_statement`) - the ledger never claims a number nobody saw.

_CONFIDENCE = {"tel_link": 90, "website_text": 80, "owner_statement": 70}


def check_contact_page(website: str, *, _fetch: Callable[[str], audit.Page] | None = None) -> dict:
    """Fetch a business's homepage and return both evidenced facts.

    One fetch, two facts. Failure is a fact here too (see
    `find_email_on_site`): a dead site yields empty results and a `detail`,
    never an exception, because a single broken site must not stop a pass.
    """
    url = _normalize(website)
    if not url:
        return {"phones": [], "reason": "not_found", "site_url": "",
                "detail": "no website on file",
                "owner": find_owner_name("")}

    fetcher = _fetch or audit.fetch

    try:
        page = fetcher(url)
        if (page.error or page.status >= 400) and url.lower().startswith("https://"):
            try:
                alt = fetcher("http://" + url[len("https://"):])
            except Exception:  # noqa: BLE001 - a fallback that fails changes nothing
                alt = None
            if alt is not None and alt.error is None and alt.status < 400:
                page = alt
    except Exception as exc:  # noqa: BLE001 - timeout/dns/tls all mean "no page"
        return {"phones": [], "reason": "not_found", "site_url": url,
                "detail": f"{type(exc).__name__}: {exc}",
                "owner": find_owner_name("")}

    if page.error or page.status >= 400:
        return {"phones": [], "reason": "not_found",
                "site_url": page.url or url,
                "detail": page.error or f"home page returned HTTP {page.status}",
                "owner": find_owner_name("")}

    body = page.text or ""
    found = find_phones(body, page.url or url)
    found["owner"] = find_owner_name(body)
    return found


def store_contact_phone(conn, contact_id: str, result: dict) -> dict:
    """Write an extraction result onto a contact through the LR-01 ledger.

    Nothing is written when the page printed no number: `not_found` stores
    nothing, so a later reader can tell "we looked and there was none" from
    "somebody typed a number". The ledger call runs first because it validates
    the contact and the evidence together - a caller bug raises here instead of
    half-updating a row.
    """
    phones = list(result.get("phones") or [])
    owner = result.get("owner") or {}
    owner_found = owner.get("reason") == "found" and bool(owner.get("name"))

    if not phones and not owner_found:
        return {**result, "stored": False}

    primary = phones[0] if phones else None
    method = "tel_link" if primary and primary.get("found_in") == "tel_link" else "website_text"
    source = method if primary else "owner_statement"

    ledger = db.record_contact_provenance(
        conn,
        contact_id,
        source=source,
        source_url=(primary or {}).get("source_url") or result.get("site_url") or None,
        confidence=_CONFIDENCE[source],
    )

    if primary:
        conn.execute(
            "UPDATE contacts SET phone = ?, phone_source = ?, phone_url = ? WHERE id = ?",
            (primary["phone"], method, primary.get("source_url"), contact_id),
        )
    if owner_found:
        # A human-entered name is never overwritten by an extractor.
        conn.execute(
            "UPDATE contacts SET full_name = COALESCE(NULLIF(full_name, ''), ?),"
            " title = COALESCE(NULLIF(title, ''), ?) WHERE id = ?",
            (owner["name"], owner.get("role"), contact_id),
        )

    conn.commit()
    row = conn.execute("SELECT * FROM contacts WHERE id = ?", (contact_id,)).fetchone()
    return {**result, "stored": True, "contact": dict(row) if row else ledger}


def enrich_contact_phone(conn, contact_id: str, website: str, *,
                         _fetch: Callable[[str], audit.Page] | None = None) -> dict:
    """Fetch, extract and store one contact's phone and owner, or store nothing."""
    return store_contact_phone(conn, contact_id, check_contact_page(website, _fetch=_fetch))
