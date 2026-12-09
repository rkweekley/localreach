"""Enrichment providers, registered like discovery providers.

The rule this module exists to enforce is narrow and load-bearing: a provider
that is switched off is *unavailable*, and an unavailable provider is never
reported as a provider that looked and found nothing. Tools that blur that
line let you believe your coverage is complete when it is only off.

Nothing paid is enabled by default. `WebsiteExtractor` is keyless, ships in
the box and is the only provider on out of the box. Any other provider an
operator adds must first be named in `ENRICHMENT_PROVIDERS`, and until then it
reports `not_enabled`.
"""

from __future__ import annotations

from typing import Iterable

from .. import audit, enrich
from .base import (
    EnrichContext,
    EnrichProvider,
    EnrichResult,
    EnrichmentUnavailable,
)

__all__ = [
    "CANDIDATES",
    "PROVIDERS",
    "WebsiteExtractor",
    "active",
    "coverage",
    "describe",
    "get",
    "run",
]


class WebsiteExtractor(EnrichProvider):
    """The built-in website extractor (LR-02/LR-03).

    Keyless: it reads the business's own site with the same fetcher the audit
    trail uses, so every email and phone it reports carries a page behind it.
    It is enabled out of the box because it costs nothing and needs no account.
    """

    name = "website"
    label = "Business website (built-in)"
    keyless = True
    default_enabled = True

    def enrich(self, ctx: EnrichContext) -> EnrichResult:
        site = (ctx.website or "").strip()
        result = EnrichResult(site_url=site)

        if not site:
            result.detail = "no website on file"
            return result

        # Both extractors inspect the same homepage. Memoising the fetcher keeps
        # that to one request per URL (the https -> http fallback included)
        # instead of two passes over a small business's site.
        cache: dict[str, object] = {}

        def fetch(url: str):
            if url not in cache:
                cache[url] = (ctx.fetch or audit.fetch)(url)
            return cache[url]

        details: list[str] = []
        if ctx.wants("email"):
            found = enrich.find_email_on_site(site, _fetch=fetch)
            result.emails = list(found.get("emails") or [])
            result.site_url = found.get("site_url") or result.site_url
            if not result.emails and found.get("detail"):
                details.append(found["detail"])

        if ctx.wants("phone"):
            found = enrich.check_contact_page(site, _fetch=fetch)
            result.phones = list(found.get("phones") or [])
            owner = found.get("owner") or {}
            if owner.get("reason") == "found":
                result.owner = owner
            result.site_url = found.get("site_url") or result.site_url
            if not result.phones and found.get("detail"):
                details.append(found["detail"])

        result.requests = len(cache)
        result.reason = "found" if result.found else "not_found"
        if not result.found:
            result.detail = "; ".join(dict.fromkeys(details)) or (
                "no email, phone or owner name found on the site"
            )
        return result


# The registry. A provider is only reachable if it is listed here; adding a
# paid one is a code change *and* a config change, never a config change alone.
PROVIDERS: list[EnrichProvider] = [WebsiteExtractor()]
BY_NAME = {p.name: p for p in PROVIDERS}

# Vendors evaluated for enrichment but deliberately not wired: licensing and
# terms are a human decision. Recorded here so a later pass does not have to
# redo the search, and so nobody mistakes "candidate" for "integrated".
CANDIDATES: tuple[dict, ...] = (
    {
        "name": "hunter",
        "label": "Hunter.io",
        "kind": "email finder / verification",
        "note": "Candidate only - pricing and terms need human review before any integration.",
    },
    {
        "name": "apollo",
        "label": "Apollo.io",
        "kind": "contact and firmographic data",
        "note": "Candidate only - pricing and terms need human review before any integration.",
    },
    {
        "name": "clearbit",
        "label": "Clearbit (Breeze Intelligence)",
        "kind": "company and contact enrichment",
        "note": "Candidate only - pricing and terms need human review before any integration.",
    },
)

NOTE = (
    "A disabled or unconfigured provider is unavailable - never a source that "
    "returned zero results."
)


def get(name: str) -> EnrichProvider | None:
    return BY_NAME.get((name or "").strip().lower())


def describe(providers: Iterable[EnrichProvider] | None = None) -> list[dict]:
    """Per-provider status, reported verbatim.

    `status` is `available` or `unavailable`; `reason` is empty when available
    and otherwise the honest cause (`not_enabled`, or why it cannot run).
    """
    rows: list[dict] = []
    for provider in providers if providers is not None else PROVIDERS:
        reason = provider.unavailable_reason()
        rows.append(
            {
                "name": provider.name,
                "label": provider.label,
                "keyless": bool(provider.keyless),
                "enabled": bool(provider.enabled()),
                "status": "unavailable" if reason else "available",
                "reason": reason,
            }
        )
    return rows


def coverage() -> dict:
    """Everything an operator needs to judge coverage before a single call."""
    rows = describe()
    return {
        "providers": rows,
        "enabled": [row["name"] for row in rows if row["enabled"]],
        "unavailable": [
            {"name": row["name"], "reason": row["reason"]}
            for row in rows
            if row["status"] == "unavailable"
        ],
        "candidates": [dict(candidate) for candidate in CANDIDATES],
        "note": NOTE,
    }


def active(
    providers: Iterable[EnrichProvider] | None = None,
) -> tuple[list[EnrichProvider], list[dict]]:
    """Split the registry into the providers that may run and the ones skipped.

    A skipped provider is reported with `status: unavailable` and its reason -
    never with a zero count, because nothing was counted.
    """
    chosen: list[EnrichProvider] = []
    skipped: list[dict] = []
    for provider in providers if providers is not None else PROVIDERS:
        reason = provider.unavailable_reason()
        if reason:
            skipped.append(
                {"name": provider.name, "status": "unavailable", "reason": reason}
            )
        else:
            chosen.append(provider)
    return chosen, skipped


def run(
    ctx: EnrichContext, providers: Iterable[EnrichProvider] | None = None
) -> tuple[EnrichResult, dict]:
    """Run every enabled provider, merging what they find.

    A provider that raises is `unavailable` with the error and the pass carries
    on: one broken vendor must not turn into an empty contact. The returned
    report keeps per-provider status, so downstream can tell a provider that
    ran and found nothing (`available`, `reason: not_found`) from one that never
    ran (`unavailable`, `reason: not_enabled` or the error).
    """
    chosen, skipped = active(providers)

    combined = EnrichResult()
    report: dict = {
        "providers": [],
        "skipped": skipped,
        "errors": [],
        "limitations": [],
        "requests": 0,
        "found": False,
    }

    for provider in chosen:
        try:
            found = provider.enrich(ctx)
        except EnrichmentUnavailable as exc:
            entry = {
                "name": provider.name,
                "status": "unavailable",
                "reason": str(exc),
            }
            report["providers"].append(entry)
            report["errors"].append(f"{provider.name}: {exc}")
            continue
        except Exception as exc:  # noqa: BLE001 - one provider must not stop the pass
            reason = f"{type(exc).__name__}: {exc}"
            report["providers"].append(
                {"name": provider.name, "status": "unavailable", "reason": reason}
            )
            report["errors"].append(f"{provider.name}: {reason}")
            continue

        report["providers"].append(
            {
                "name": provider.name,
                "status": "available",
                "reason": found.reason,
                "emails": len(found.emails),
                "phones": len(found.phones),
                "owner": bool(found.owner),
            }
        )
        if found.reason != "found" and found.detail:
            report["limitations"].append(f"{provider.name}: {found.detail}")

        combined.emails.extend(found.emails)
        combined.phones.extend(found.phones)
        if not combined.owner and found.owner:
            combined.owner = found.owner
        if found.site_url and not combined.site_url:
            combined.site_url = found.site_url
        combined.requests += found.requests
        combined.limitations.extend(found.limitations)

    combined.reason = "found" if combined.found else "not_found"
    if not combined.found:
        combined.detail = "; ".join(report["limitations"]) or (
            "no enabled provider found an email, phone or owner name"
        )

    report["requests"] = combined.requests
    report["found"] = combined.found
    return combined, report
