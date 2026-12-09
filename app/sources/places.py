"""Google Places discovery source (Places API v1 "New", searchNearby).

Disabled unless GOOGLE_PLACES_API_KEY is set. When it is set, this is the
highest-signal source available to Reach: real business status, phone,
website, rating and review count, which is what makes the score explainable.

Behaviours that matter for honesty:

* Google caps `locationRestriction.circle` at 50,000 m. A larger radius is
  tiled into overlapping circles rather than silently truncated.
* `businessStatus` other than OPERATIONAL is dropped - a closed business is
  not a lead, and paying for one is worse than not finding it.
* Results are billed per request, so the call count is capped by
  `MAX_DISCOVERY_QUERIES` and reported on the run.
"""

from __future__ import annotations

import json
import math
import time

from .. import taxonomy
from .base import (Candidate, SearchContext, SearchResult, Source, SourceUnavailable,
                   http_get)

ENDPOINT = "https://places.googleapis.com/v1/places:searchNearby"
ATTRIBUTION = "Google Places API - business listing data as published by Google"
MAX_CIRCLE_M = 50000.0
MAX_TILES = 24
PAGE_CAP = 20            # API maximum per page
FIELD_MASK = ",".join([
    "places.id",
    "places.displayName",
    "places.formattedAddress",
    "places.location",
    "places.types",
    "places.primaryType",
    "places.websiteUri",
    "places.nationalPhoneNumber",
    "places.rating",
    "places.userRatingCount",
    "places.businessStatus",
    "places.addressComponents",
])


def tiles_for(lat: float, lng: float, radius_mi: float) -> list[dict]:
    """Overlapping circles the provider will actually accept."""
    radius_m = radius_mi * 1609.34
    if radius_m <= MAX_CIRCLE_M:
        return [{"lat": lat, "lng": lng, "radius_m": radius_m, "ring": 0}]
    tile_m = MAX_CIRCLE_M * 0.95
    out = [{"lat": lat, "lng": lng, "radius_m": tile_m, "ring": 0}]
    tile_mi = tile_m / 1609.34
    step = tile_mi * 1.5
    rings = int(math.ceil((radius_mi - tile_mi) / step)) + 1
    for ring in range(1, rings + 1):
        dist = ring * step
        if dist > radius_mi:
            break
        count = max(6, int(round(2 * math.pi * dist / step)))
        for i in range(count):
            ang = 2 * math.pi * i / count
            dlat = (dist * math.cos(ang)) / 69.0
            dlng = (dist * math.sin(ang)) / max(1e-6, 69.0 * math.cos(math.radians(lat)))
            out.append({"lat": lat + dlat, "lng": lng + dlng, "radius_m": tile_m, "ring": ring})
            if len(out) >= MAX_TILES:
                return out
    return out


def _component(components: list[dict], *wanted: str) -> str:
    for c in components or []:
        types = set(c.get("types") or [])
        if types & set(wanted):
            return (c.get("shortText") or c.get("longText") or "").strip()
    return ""


def place_to_candidate(place: dict, fallback_category: str = "") -> Candidate | None:
    name = ((place.get("displayName") or {}).get("text") or "").strip()
    if not name:
        return None
    if (place.get("businessStatus") or "OPERATIONAL") != "OPERATIONAL":
        return None
    loc = place.get("location") or {}
    types = [t for t in (place.get("types") or []) if t]
    primary = place.get("primaryType")
    if primary and primary not in types:
        types.insert(0, primary)
    key, why = taxonomy.classify(name, types, hint=primary or "")
    if not key and fallback_category:
        key, why = fallback_category, "selected category"
    cat = taxonomy.CATEGORIES.get(key or "", {})
    comps = place.get("addressComponents") or []
    street = " ".join(x for x in [(_component(comps, "street_number")), (_component(comps, "route"))] if x)
    return Candidate(
        name=name,
        source="places",
        source_ref=f"places:{place.get('id','')}",
        category=key or "",
        category_group=cat.get("group", ""),
        address1=street or (place.get("formattedAddress") or ""),
        city=_component(comps, "locality", "postal_town", "sublocality"),
        state=_component(comps, "administrative_area_level_1"),
        postal_code=_component(comps, "postal_code"),
        country=_component(comps, "country") or "US",
        latitude=loc.get("latitude"),
        longitude=loc.get("longitude"),
        phone=place.get("nationalPhoneNumber") or "",
        website=place.get("websiteUri") or "",
        rating=place.get("rating"),
        review_count=int(place.get("userRatingCount") or 0),
        license_note=ATTRIBUTION,
        provider_types=types,
        raw={"primary_type": primary, "match": why, "formatted_address": place.get("formattedAddress")},
    )


class Places(Source):
    name = "places"
    label = "Google Places"

    def configured(self) -> bool:
        try:
            from ..config import get_settings
            return bool(get_settings().google_places_api_key)
        except Exception:
            return False

    def why_unavailable(self) -> str:
        return ("Google Places is not configured - set GOOGLE_PLACES_API_KEY to enable it. "
                "Discovery still runs on OpenStreetMap, which has no ratings or business status.")

    def search(self, ctx: SearchContext) -> SearchResult:
        res = SearchResult()
        if not self.configured():
            res.limitations.append(self.why_unavailable())
            return res
        centers = (ctx.scope or {}).get("centers") or []
        if not centers:
            res.limitations.append("no search centres were resolved for this campaign")
            return res

        included = taxonomy.places_types(ctx.categories or [])
        if not included:
            res.limitations.append("no Google place types could be derived from the selected categories")
            return res

        from ..config import get_settings
        s = get_settings()
        budget = max(1, int(s.max_discovery_queries))
        per_page = max(PAGE_CAP, min(PAGE_CAP, ctx.limit))

        jobs: list[dict] = []
        for c in centers:
            radius = float(c.get("radius_mi") or ctx.scope.get("radius_mi") or 25)
            for t in tiles_for(float(c["lat"]), float(c["lng"]), radius):
                t["label"] = c.get("label")
                jobs.append(t)
        if len(jobs) > budget:
            res.limitations.append(
                f"requested area needs {len(jobs)} Places requests; this run used the first {budget} "
                "and the remaining tiles are unsearched - treat the result as a partial sweep")
            jobs = jobs[:budget]
        res.queries = len(jobs)

        headers = {
            "Content-Type": "application/json",
            "X-Goog-Api-Key": s.google_places_api_key,
            "X-Goog-FieldMask": FIELD_MASK,
        }
        for i, job in enumerate(jobs):
            if ctx.remaining() <= 5:
                res.limitations.append("stopped before the provider deadline; remaining tiles were not queried")
                break
            ctx.tick(f"Google Places tile {i + 1}/{len(jobs)} near {job.get('label') or 'centre'}",
                     int(48 + (i / max(1, len(jobs))) * 35))
            page_token = ""
            for page in range(2):   # one page + one continuation keeps cost bounded
                payload = {
                    "includedTypes": included[:50],
                    "maxResultCount": per_page,
                    "locationRestriction": {"circle": {
                        "center": {"latitude": job["lat"], "longitude": job["lng"]},
                        "radius": float(job["radius_m"]),
                    }},
                }
                if page_token:
                    payload["pageToken"] = page_token
                try:
                    status, body = http_get(ENDPOINT, data=json.dumps(payload).encode(),
                                            headers=headers, timeout=25)
                except SourceUnavailable as e:
                    res.errors.append(f"places: {e}")
                    break
                res.requests += 1
                if status != 200:
                    detail = body[:220].decode("utf-8", "replace")
                    res.errors.append(f"places HTTP {status}: {detail}")
                    if status in (401, 403):
                        res.limitations.append(
                            "Google Places rejected the request - the key may be missing Places API (New) "
                            "enablement or billing; no Places results are included in this run")
                        return res
                    break
                try:
                    data = json.loads(body)
                except Exception:
                    res.errors.append("places returned a body that was not JSON")
                    break
                for place in data.get("places") or []:
                    cand = place_to_candidate(place, ctx.categories[0] if len(ctx.categories) == 1 else "")
                    if cand:
                        cand.raw["tile"] = {"label": job.get("label"), "ring": job.get("ring")}
                        res.candidates.append(cand)
                        res.returned += 1
                page_token = data.get("nextPageToken") or ""
                if not page_token:
                    break
            time.sleep(0.2)
        ctx.tick("Google Places sweep complete", 84)
        return res
