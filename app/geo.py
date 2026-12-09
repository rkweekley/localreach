"""Geography: turn a human's "50 miles around Akron, Ohio" into something a
provider can actually query, and say out loud when it cannot.

Two rules from the assignment are enforced here, not in the UI copy:

  1. "Use the business's physical location as the default search center" -
     `default_center()` reads the client business row, and only falls back to
     geocoding a stated address.
  2. "Do not silently substitute a different search radius" - resolve() never
     shrinks a radius. When a request cannot be served faithfully (a nation
     query, a radius a provider truncates, a state we have no centroid for) it
     returns the requested values untouched plus `caveats`, and the run record
     keeps them. The operator sees the limitation instead of a short result
     list that looks complete.
"""

from __future__ import annotations

import json
import math
import sqlite3
import time
import urllib.parse
import urllib.request
from typing import Iterable

USER_AGENT = "Reach/1.2 (prospect research; contact: ops@cyberalsolutions.com)"
_EARTH_MI = 3958.7613

# State / DC centroids. Only needed for nationwide and multi-state sweeps, where
# we query around each state in turn; being a few dozen miles off centre only
# changes which businesses fall inside the first page.
STATE_CENTROIDS: dict[str, tuple[float, float, str]] = {
    "AL": (32.806, -86.791, "Alabama"), "AK": (61.370, -152.404, "Alaska"),
    "AZ": (33.729, -111.431, "Arizona"), "AR": (34.969, -92.373, "Arkansas"),
    "CA": (36.116, -119.682, "California"), "CO": (39.059, -105.311, "Colorado"),
    "CT": (41.597, -72.755, "Connecticut"), "DE": (39.319, -75.507, "Delaware"),
    "DC": (38.897, -77.026, "District of Columbia"), "FL": (27.766, -81.687, "Florida"),
    "GA": (33.040, -83.643, "Georgia"), "HI": (21.094, -157.498, "Hawaii"),
    "ID": (44.240, -114.479, "Idaho"), "IL": (40.349, -88.986, "Illinois"),
    "IN": (39.849, -86.258, "Indiana"), "IA": (42.011, -93.210, "Iowa"),
    "KS": (38.526, -96.726, "Kansas"), "KY": (37.668, -84.670, "Kentucky"),
    "LA": (31.169, -91.867, "Louisiana"), "ME": (44.693, -69.381, "Maine"),
    "MD": (39.064, -76.799, "Maryland"), "MA": (42.230, -71.530, "Massachusetts"),
    "MI": (43.327, -84.536, "Michigan"), "MN": (45.694, -93.900, "Minnesota"),
    "MS": (32.741, -89.678, "Mississippi"), "MO": (38.456, -92.288, "Missouri"),
    "MT": (46.921, -110.454, "Montana"), "NE": (41.125, -98.268, "Nebraska"),
    "NV": (38.313, -117.055, "Nevada"), "NH": (43.452, -71.564, "New Hampshire"),
    "NJ": (40.298, -74.521, "New Jersey"), "NM": (34.840, -106.248, "New Mexico"),
    "NY": (42.165, -74.948, "New York"), "NC": (35.630, -79.806, "North Carolina"),
    "ND": (47.528, -99.784, "North Dakota"), "OH": (40.388, -82.764, "Ohio"),
    "OK": (35.565, -96.928, "Oklahoma"), "OR": (44.572, -122.070, "Oregon"),
    "PA": (40.590, -77.209, "Pennsylvania"), "RI": (41.680, -71.511, "Rhode Island"),
    "SC": (33.856, -80.945, "South Carolina"), "SD": (44.299, -99.438, "South Dakota"),
    "TN": (35.747, -86.692, "Tennessee"), "TX": (31.054, -97.563, "Texas"),
    "UT": (40.150, -111.862, "Utah"), "VT": (44.045, -72.710, "Vermont"),
    "VA": (37.769, -78.169, "Virginia"), "WA": (47.400, -121.490, "Washington"),
    "WV": (38.491, -80.954, "West Virginia"), "WI": (44.268, -89.616, "Wisconsin"),
    "WY": (42.756, -107.302, "Wyoming"),
}

RADIUS_CHOICES = [5, 10, 25, 50, 75, 100, 150, 250, 500]

AREA_KINDS = ["city", "zip", "county", "state", "states", "country", "nationwide", "polygon", "point"]


def haversine_mi(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * _EARTH_MI * math.asin(min(1.0, math.sqrt(a)))


def bbox(lat: float, lng: float, radius_mi: float) -> tuple[float, float, float, float]:
    """(south, west, north, east) for a radius around a point."""
    dlat = radius_mi / 69.0
    dlng = radius_mi / max(1e-6, 69.0 * math.cos(math.radians(lat)))
    return (lat - dlat, lng - dlng, lat + dlat, lng + dlng)


def _http_json(url: str, timeout: int = 12) -> object:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _cache_get(conn: sqlite3.Connection, key: str) -> dict | None:
    row = conn.execute("SELECT label, lat, lng, raw FROM geo_cache WHERE key = ?", (key,)).fetchone()
    if not row:
        return None
    try:
        raw = json.loads(row["raw"]) if row["raw"] else {}
    except Exception:
        raw = {}
    return {"label": row["label"], "lat": row["lat"], "lng": row["lng"], "raw": raw, "cached": True}


def _cache_put(conn: sqlite3.Connection, key: str, kind: str, label: str, lat: float, lng: float, raw: object, provider: str) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO geo_cache (key, kind, label, lat, lng, raw, provider, fetched_at) VALUES (?,?,?,?,?,?,?,?)",
        (key, kind, label, lat, lng, json.dumps(raw)[:8000], provider, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())),
    )
    conn.commit()


def _nominatim(conn: sqlite3.Connection, query: str) -> dict | None:
    key = "nominatim:" + " ".join(query.lower().split())
    hit = _cache_get(conn, key)
    if hit:
        return hit
    url = "https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode(
        {"q": query, "format": "jsonv2", "limit": 1, "addressdetails": 1, "countrycodes": "us"}
    )
    try:
        data = _http_json(url)
    except Exception:
        return None
    if not isinstance(data, list) or not data:
        return None
    d = data[0]
    try:
        lat, lng = float(d["lat"]), float(d["lon"])
    except Exception:
        return None
    out = {"label": d.get("display_name", query), "lat": lat, "lng": lng, "raw": d, "cached": False}
    _cache_put(conn, key, "geocode", out["label"][:300], lat, lng, d, "nominatim")
    return out


def _zip(conn: sqlite3.Connection, code: str) -> dict | None:
    code = "".join(ch for ch in (code or "") if ch.isdigit())[:5]
    if len(code) != 5:
        return None
    key = f"zippopotam:us-{code}"
    hit = _cache_get(conn, key)
    if hit:
        return hit
    try:
        data = _http_json(f"https://api.zippopotam.us/us/{code}")
    except Exception:
        return None
    places = (data or {}).get("places") or []
    if not places:
        return None
    p = places[0]
    try:
        lat, lng = float(p["latitude"]), float(p["longitude"])
    except Exception:
        return None
    label = f'{p.get("place name", "")}, {p.get("state abbreviation", "")} {code}'.strip(", ")
    out = {"label": label, "lat": lat, "lng": lng, "raw": data, "cached": False,
           "city": p.get("place name"), "state": p.get("state abbreviation")}
    _cache_put(conn, key, "geocode", label, lat, lng, data, "zippopotam")
    return out


def geocode(conn: sqlite3.Connection, query: str, kind: str = "") -> dict | None:
    """Resolve free text to a point, ZIP first when the text looks like one."""
    q = (query or "").strip().rstrip(",")
    if not q:
        return None
    digits = "".join(ch for ch in q if ch.isdigit())
    if kind == "zip" or (len(digits) == 5 and len(q) <= 10):
        hit = _zip(conn, digits)
        if hit:
            return hit
    return _nominatim(conn, q)


def default_center(business: dict | None, conn: sqlite3.Connection | None = None) -> dict | None:
    """A business's own location, else a geocode of its stated address.

    The `businesses` table stores `address1` / `latitude` / `longitude`; agent
    payloads tend to say `address` / `lat` / `lng`. Accept both rather than
    losing a centre to a key-name mismatch.
    """
    if not business:
        return None
    lat = business.get("latitude", business.get("lat"))
    lng = business.get("longitude", business.get("lng", business.get("long")))
    if lat not in (None, "") and lng not in (None, ""):
        try:
            return {"label": business.get("address1") or business.get("address") or business.get("city")
                    or business.get("name") or "business location",
                    "lat": float(lat), "lng": float(lng), "source": "business row"}
        except Exception:
            pass
    addr = " ".join(str(x) for x in [
        business.get("address1") or business.get("address"), business.get("city"),
        business.get("state"), business.get("postal_code") or business.get("zip"),
    ] if x)
    if addr and conn is not None:
        hit = geocode(conn, addr)
        if hit:
            hit["source"] = "geocoded business address"
            return hit
    return None


def resolve(conn: sqlite3.Connection, *, kind: str = "city", value: str = "",
            states: Iterable[str] | None = None, radius_mi: float = 25,
            lat: float | None = None, lng: float | None = None,
            polygon: list | None = None, label: str = "",
            per_state_radius: float = 75.0) -> dict:
    """Build a search scope. Never adjusts `radius_mi` down; reports limits instead."""
    kind = (kind or "city").strip().lower()
    caveats: list[str] = []
    try:
        radius = float(radius_mi or 0)
    except Exception:
        radius = 0.0
    if radius <= 0:
        radius = 25.0

    state_list = [s.strip().upper() for s in (states or []) if (s or "").strip()]
    centers: list[dict] = []
    out = {"kind": kind, "label": label or value or "search area", "lat": lat, "lng": lng,
           "radius_mi": radius, "states": state_list, "polygon": polygon or [],
           "centers": centers, "caveats": caveats}

    if kind == "polygon" and polygon:
        pts = [(float(p[0]), float(p[1])) for p in polygon if len(p) >= 2]
        if len(pts) >= 3:
            clat = sum(p[0] for p in pts) / len(pts)
            clng = sum(p[1] for p in pts) / len(pts)
            span = max(haversine_mi(clat, clng, p[0], p[1]) for p in pts)
            out.update(lat=clat, lng=clng, radius_mi=max(radius, span))
            centers.append({"lat": clat, "lng": clng, "label": out["label"], "radius_mi": out["radius_mi"]})
            caveats.append("custom area is searched as a circle around its centre; the drawn edge is approximate")
            return out
        caveats.append("custom area needs at least three points; fell back to the named location")

    if kind in ("nationwide", "country"):
        out["kind"] = "nationwide"
        out["label"] = label or "Nationwide (state-by-state)"
        for abbr, (slat, slng, sname) in STATE_CENTROIDS.items():
            if state_list and abbr not in state_list:
                continue
            centers.append({"lat": slat, "lng": slng, "label": sname, "state": abbr,
                            "radius_mi": per_state_radius})
        caveats.append(
            f"nationwide is swept state by state at a {int(per_state_radius)}-mile radius per state centre, "
            "not a continuous national crawl - rural and border areas between centres are under-covered, "
            "and each run advances only as far as its provider budget allows")
        if not centers:
            caveats.append("no state centroids matched the requested state list")
        return out

    if kind == "states" or (state_list and not value):
        out["kind"] = "states"
        out["label"] = label or ", ".join(state_list) or "selected states"
        for abbr in state_list:
            c = STATE_CENTROIDS.get(abbr)
            if not c:
                caveats.append(f"unknown state code {abbr!r} skipped")
                continue
            centers.append({"lat": c[0], "lng": c[1], "label": c[2], "state": abbr,
                            "radius_mi": max(radius, per_state_radius)})
        if not centers:
            caveats.append("no valid states supplied; nothing was searched")
        return out

    # Single point: explicit coords win, then ZIP, then free-text geocode.
    point = None
    if lat is not None and lng is not None:
        point = {"label": label or value or f"{lat},{lng}", "lat": float(lat), "lng": float(lng)}
    else:
        point = geocode(conn, value, kind)
    if not point:
        caveats.append(f"could not resolve {value!r} to a location; no search was run")
        out["centers"] = []
        return out

    out.update(lat=point["lat"], lng=point["lng"])
    out["label"] = label or point.get("label") or value
    out["resolved_from"] = point.get("label")
    centers.append({"lat": point["lat"], "lng": point["lng"], "label": out["label"], "radius_mi": radius})
    if radius > 250:
        caveats.append(
            f"{int(radius)}-mile radius is requested as-is, but directory providers return a bounded number of "
            "results per query; expect the first pages near the centre and confirm the shortfall is logged on the run")
    return out


def in_scope(scope: dict, blat: float | None, blng: float | None) -> bool:
    """Distance test against every centre in the scope."""
    if blat is None or blng is None:
        return False
    for c in scope.get("centers") or []:
        if haversine_mi(float(blat), float(blng), c["lat"], c["lng"]) <= float(c.get("radius_mi") or scope.get("radius_mi") or 25):
            return True
    return False


def distance_to_scope(scope: dict, blat: float | None, blng: float | None) -> float | None:
    if blat is None or blng is None:
        return None
    best = None
    for c in scope.get("centers") or []:
        d = haversine_mi(float(blat), float(blng), c["lat"], c["lng"])
        best = d if best is None else min(best, d)
    return best


def describe(scope: dict) -> str:
    """One line a human can read in a run log."""
    if not scope:
        return "no area selected"
    kind = scope.get("kind")
    if kind == "nationwide":
        n = len(scope.get("centers") or [])
        return f"{scope.get('label')} - {n} state centre(s)"
    mi = scope.get("radius_mi")
    centres = scope.get("centers") or []
    where = scope.get("label") or scope.get("resolved_from") or "unknown"
    if len(centres) > 1:
        return f"{where} - {len(centres)} centres at {int(mi or 0)} mi each"
    return f"{where} - {int(mi or 0)} mi radius"
