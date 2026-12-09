"""Pluggable prospect-discovery sources.

Import the registry, never a concrete provider:

    from app.sources import registry
    candidates, report = registry.run_sources(ctx, campaign.get("source") or "auto")
"""

from .base import (Candidate, SearchContext, SearchResult, Source, SourceUnavailable,
                   clean_name, domain_from_website, normalize_phone)
from . import registry  # noqa: F401  (re-exported for convenience)

__all__ = [
    "Candidate", "SearchContext", "SearchResult", "Source", "SourceUnavailable",
    "clean_name", "domain_from_website", "normalize_phone", "registry",
]
