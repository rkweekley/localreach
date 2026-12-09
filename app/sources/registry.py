"""Registry of discovery sources.

`active()` is what the campaign runner calls. It returns the sources that can
actually answer right now, in preference order, plus a description of every
source that was skipped and why. The runner writes that list onto the run
record, so an operator can always tell the difference between "we searched and
found little" and "we could not search".
"""

from __future__ import annotations

from .base import Candidate, SearchContext, SearchResult, Source, SourceUnavailable
from .osm import OSM
from .places import Places

SOURCES: list[Source] = [Places(), OSM()]   # richest data first; OSM always available
BY_NAME = {s.name: s for s in SOURCES}


def get(name: str) -> Source | None:
    return BY_NAME.get((name or "").strip().lower())


def describe() -> list[dict]:
    return [{"name": s.name, "label": s.label, "configured": s.configured(),
             "why": "" if s.configured() else s.why_unavailable()} for s in SOURCES]


def active(preferred: str = "") -> tuple[list[Source], list[dict]]:
    """Sources to use for one run, plus a description of every one that was skipped.

    A named provider that is not configured does NOT silently turn into "use
    everything else and say nothing": the swap is recorded, because an operator
    who asked for Google Places should never be handed OpenStreetMap results
    that look like they came from Places.
    """
    chosen: list[Source] = []
    skipped: list[dict] = []
    want = (preferred or "auto").strip().lower()
    explicit = want not in ("", "auto", "all")
    for s in SOURCES:
        if explicit and s.name != want:
            skipped.append({"name": s.name, "label": s.label, "reason": "not selected for this campaign"})
            continue
        if not s.configured():
            skipped.append({"name": s.name, "label": s.label, "reason": s.why_unavailable()})
            continue
        chosen.append(s)
    if explicit and not chosen:
        fallback = [s for s in SOURCES if s.configured()]
        ran = ", ".join(s.label for s in fallback) or "no source at all"
        for s in fallback:
            skipped = [x for x in skipped if x["name"] != s.name]
        requested = BY_NAME.get(want)
        skipped.insert(0, {
            "name": want,
            "label": requested.label if requested else want,
            "reason": f"requested provider was unavailable — this run used {ran} instead",
        })
        chosen = fallback
    return chosen, skipped


def run_sources(ctx: SearchContext, preferred: str = "") -> tuple[list[Candidate], dict]:
    """Query every active source, return deduped-by-provenance candidates + a report."""
    sources, skipped = active(preferred)
    candidates: list[Candidate] = []
    report = {"sources": [], "skipped": skipped, "requests": 0, "queries": 0,
              "limitations": [], "errors": []}
    for src in sources:
        try:
            res: SearchResult = src.search(ctx)
        except SourceUnavailable as e:
            report["sources"].append({"name": src.name, "ok": False, "error": str(e)})
            report["errors"].append(f"{src.name}: {e}")
            continue
        except Exception as e:  # a provider bug must not kill the whole run
            report["sources"].append({"name": src.name, "ok": False, "error": f"{type(e).__name__}: {e}"})
            report["errors"].append(f"{src.name}: {type(e).__name__}: {e}")
            continue
        report["sources"].append({"name": src.name, "ok": True, "returned": res.returned,
                                  "queries": res.queries, "requests": res.requests})
        report["requests"] += res.requests
        report["queries"] += res.queries
        report["limitations"].extend(f"{src.label}: {x}" for x in res.limitations)
        report["errors"].extend(f"{src.label}: {x}" for x in res.errors)
        candidates.extend(res.candidates)
    return candidates, report
