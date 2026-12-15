"""OpenStreetMap / Overpass discovery source.

Free, no API key, and licensed for reuse with attribution (ODbL 1.0). It is the
default source because Reach must work the moment it is installed - a prospect
engine that is dark until somebody buys a Google key is not a product.

What Overpass cannot tell us, it does not pretend to: no ratings, no review
counts, and no guarantee that a mapped business is still trading. Every row
carries `source='osm'` and an attribution note so the UI can label it.

Large radii are *tiled*, not shrunk. A 50-mile search becomes a ring of
sub-searches that together cover the requested disc; the run record reports how
many tiles were queried and how many the budget allowed.
"""

from __future__ import annotations

import json
import math
import time

from .. import taxonomy
from .base import (Candidate, SearchContext, SearchResult, Source, SourceUnavailable,
                   http_get, pick_list)

OVERPASS = "https://overpass-api.de/api/interpreter"
# Public Overpass instances are shared and routinely at capacity (HTTP 429/5xx).
# Rotating across mirrors turns a single overloaded endpoint into a retry instead
# of a silent zero-result run. The primary stays configurable via OSM_OVERPASS_URL;
# the mirrors are fallbacks only, tried in order after the primary.
MIRRORS = (
    "https://overpass.osm.ch/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
)
ATTRIBUTION = "© OpenStreetMap contributors, ODbL 1.0 (openstreetmap.org/copyright)"
MAX_TILE_MI = 25.0          # tiles larger than this strain Overpass and time out
MAX_TILES = 24              # politeness + budget ceiling per source call
PAUSE_S = 2.0               # between Overpass calls; the public instance is shared
QUERY_TIMEOUT_S = 90


def _overpass_url() -> str:
    try:
        from ..config import get_settings
        return get_settings().osm_overpass_url or OVERPASS
    except Exception:
        return OVERPASS


def _mirrors() -> list[str]:
    """Primary first, then the public mirrors, deduplicated."""
    primary = _overpass_url()
    return [primary] + [m for m in MIRRORS if m != primary]


def tiles_for(lat: float, lng: float, radius_mi: float) -> list[dict]:
    """Cover a disc with overlapping circles instead of shrinking it."""
    if radius_mi <= MAX_TILE_MI:
        return [{"lat": lat, "lng": lng, "radius_mi": radius_mi, "ring": 0}]
    tile = MAX_TILE_MI
    out = [{"lat": lat, "lng": lng, "radius_mi": tile, "ring": 0}]
    rings = int(math.ceil((radius_mi - tile) / (tile * 1.6))) + 1
    for ring in range(1, rings + 1):
        dist = ring * tile * 1.6
        if dist > radius_mi:
            break
        count = max(6, int(round(2 * math.pi * dist / (tile * 1.6))))
        for i in range(count):
            ang = 2 * math.pi * i / count
            dlat = (dist * math.cos(ang)) / 69.0
            dlng = (dist * math.sin(ang)) / max(1e-6, 69.0 * math.cos(math.radians(lat)))
            out.append({"lat": lat + dlat, "lng": lng + dlng, "radius_mi": tile, "ring": ring})
            if len(out) >= MAX_TILES:
                return out
    return out


def build_query(filters: list[tuple[str, str | None]], lat: float, lng: float, radius_mi: float,
                limit: int) -> str:
    around = f"around:{int(radius_mi * 1609.34)},{lat:.5f},{lng:.5f}"
    lines = []
    for key, value in filters:
        sel = f'["{key}"]' if value in (None, "", "*") else f'["{key}"="{value}"]'
        lines.append(f"  nwr{sel}({around});")
    body = "\n".join(lines)
    return (f"[out:json][timeout:{QUERY_TIMEOUT_S}];\n(\n{body}\n);\n"
            f"out tags center {int(max(50, limit))};")


def _filters_for(categories: list[str], keywords: list[str]) -> list[tuple[str, str | None]]:
    filters = taxonomy.osm_tags(categories or [])
    if not filters:
        # No categories means no query we can justify. Say so rather than
        # sweeping every named business on the planet.
        raise SourceUnavailable("no OSM tag filters could be derived from the selected categories")
    seen, out = set(), []
    for key, value in filters:
        token = (key, value)
        if token not in seen:
            seen.add(token)
            out.append(token)
    return out


def _tags_to_types(tags: dict) -> list[str]:
    types = []
    for key in ("amenity", "shop", "office", "healthcare", "craft", "tourism", "leisure",
                "industrial", "building", "landuse", "man_made"):
        v = tags.get(key)
        if v:
            types.append(str(v))
    for key in ("healthcare:speciality", "medical_system:western", "social_facility"):
        v = tags.get(key)
        if v:
            types.extend(part.strip() for part in str(v).split(";"))
    return types


def _num(raw, default=None):
    try:
        return float(raw)
    except Exception:
        return default


def element_to_candidate(el: dict, category_hint: str = "") -> Candidate | None:
    tags = el.get("tags") or {}
    name = (tags.get("name") or tags.get("operator") or "").strip()
    if not name:
        return None
    center = el.get("center") or {}
    lat = _num(center.get("lat"), _num(el.get("lat")))
    lng = _num(center.get("lon"), _num(el.get("lon")))
    types = _tags_to_types(tags)
    key, why = taxonomy.classify(name, types, hint=tags.get("description") or tags.get("operator:type"))
    if not key and category_hint:
        key, why = category_hint, "selected category"
    cat = taxonomy.CATEGORIES.get(key or "", {})
    street = " ".join(x for x in [tags.get("addr:housenumber"), tags.get("addr:street")] if x)
    website = tags.get("website") or tags.get("contact:website") or ""
    phone = tags.get("phone") or tags.get("contact:phone") or ""
    ref = f"osm:{el.get('type','node')}/{el.get('id','')}"
    return Candidate(
        name=name,
        source="osm",
        source_ref=ref,
        category=key or "",
        category_group=cat.get("group", ""),
        address1=street or tags.get("addr:full", ""),
        city=tags.get("addr:city", ""),
        state=tags.get("addr:state", ""),
        postal_code=tags.get("addr:postcode", ""),
        country=tags.get("addr:country", "US") or "US",
        latitude=lat,
        longitude=lng,
        phone=phone,
        website=website,
        rating=None,
        review_count=0,
        license_note=ATTRIBUTION,
        provider_types=types,
        raw={"tags": tags, "match": why},
    )


class OSM(Source):
    name = "osm"
    label = "OpenStreetMap"

    def configured(self) -> bool:
        return True

    def search(self, ctx: SearchContext) -> SearchResult:
        res = SearchResult()
        centers = (ctx.scope or {}).get("centers") or []
        if not centers:
            res.limitations.append("no search centres were resolved for this campaign")
            return res
        filters = _filters_for(ctx.categories, ctx.keywords)

        try:
            from ..config import get_settings
            budget = max(1, int(get_settings().max_discovery_queries))
        except Exception:
            budget = 24

        jobs: list[dict] = []
        for c in centers:
            radius = float(c.get("radius_mi") or ctx.scope.get("radius_mi") or 25)
            for t in tiles_for(float(c["lat"]), float(c["lng"]), radius):
                t["label"] = c.get("label")
                jobs.append(t)
        if len(jobs) > budget:
            res.limitations.append(
                f"requested area needs {len(jobs)} Overpass queries at a {int(MAX_TILE_MI)}-mile tile size; "
                f"this run used the first {budget} and the remaining tiles are unsearched - "
                "results are a partial sweep, not the full radius")
            jobs = jobs[:budget]
        res.queries = len(jobs)

        per_query_cap = max(60, min(400, int(ctx.limit) * 3))
        mirrors = _mirrors()
        for i, job in enumerate(jobs):
            if ctx.remaining() is not None and ctx.remaining() <= 5:
                res.limitations.append("stopped before the provider deadline; remaining tiles were not queried")
                break
            ctx.tick(f"OpenStreetMap tile {i + 1}/{len(jobs)} near {job.get('label') or 'centre'}",
                     int(5 + (i / max(1, len(jobs))) * 40))
            q = build_query(filters, job["lat"], job["lng"], job["radius_mi"], per_query_cap)
            payload = None
            for mirror in mirrors:
                try:
                    status, body = http_get(mirror, data=q.encode(), timeout=QUERY_TIMEOUT_S + 15)
                except SourceUnavailable as e:
                    res.errors.append(f"overpass {mirror}: {e}")
                    time.sleep(PAUSE_S)
                    continue
                res.requests += 1
                if status != 200:
                    res.errors.append(f"overpass {mirror} HTTP {status}")
                    if status not in (429, 500, 502, 503, 504):
                        break  # non-transient: the next mirror will not help
                    time.sleep(PAUSE_S)
                    continue
                # A 200 can still be a public mirror's HTML status page, not JSON.
                try:
                    payload = json.loads(body)
                except Exception:
                    res.errors.append(f"overpass {mirror} returned a body that was not JSON")
                    time.sleep(PAUSE_S)
                    continue
                break
            if payload is None:
                continue
            for el in payload.get("elements") or []:
                cand = element_to_candidate(el, ctx.categories[0] if len(ctx.categories) == 1 else "")
                if cand:
                    cand.raw["tile"] = {"label": job.get("label"), "ring": job.get("ring")}
                    res.candidates.append(cand)
                    res.returned += 1
            if i < len(jobs) - 1:
                time.sleep(PAUSE_S)
        ctx.tick("OpenStreetMap sweep complete", 45)
        return res
