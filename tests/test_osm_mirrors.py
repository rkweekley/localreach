"""The OSM source must fall through to a mirror when the primary Overpass
instance is at capacity (429/5xx) instead of returning an empty run."""

import json

from app.sources import osm
from app.sources.base import SearchContext


def _ctx(categories=None):
    return SearchContext(
        conn=None,
        scope={"centers": [{"lat": 39.548, "lng": -81.639, "radius_mi": 10, "label": "Beverly"}]},
        categories=categories or ["restaurant"],
        limit=50,
    )


def _ok_body():
    return json.dumps({
        "elements": [{
            "type": "node", "id": 1,
            "tags": {"name": "Beverly Diner", "amenity": "restaurant"},
            "lat": 39.548, "lon": -81.639,
        }]
    }).encode()


def test_primary_at_capacity_falls_through_to_a_mirror(monkeypatch):
    calls = []

    def fake_http_get(url, *, data=None, headers=None, timeout=20):
        calls.append(url)
        if "overpass-api.de" in url:
            return 502, b"at capacity"
        return 200, _ok_body()

    monkeypatch.setattr(osm, "http_get", fake_http_get)
    res = osm.OSM().search(_ctx())

    assert res.candidates, "mirror result should be used when the primary 502s"
    assert any(c.name == "Beverly Diner" for c in res.candidates)
    assert len(calls) == 2  # primary, then first mirror
    assert any("502" in e for e in res.errors)


def test_all_endpoints_failing_is_an_empty_run_not_an_abort(monkeypatch):
    def fake_http_get(url, *, data=None, headers=None, timeout=20):
        return 503, b"unavailable"

    monkeypatch.setattr(osm, "http_get", fake_http_get)
    res = osm.OSM().search(_ctx())

    assert res.candidates == []
    assert res.errors


def test_mirror_serving_html_falls_through_to_a_working_mirror(monkeypatch):
    """Some public mirrors return a 200 with an HTML status page, not JSON.
    The source must skip those and keep trying the next mirror."""
    calls = []

    def fake_http_get(url, *, data=None, headers=None, timeout=20):
        calls.append(url)
        if "overpass-api.de" in url:
            return 502, b"at capacity"
        if "osm.ch" in url:
            return 200, b"<html>status page</html>"
        return 200, _ok_body()

    monkeypatch.setattr(osm, "http_get", fake_http_get)
    res = osm.OSM().search(_ctx())

    assert any(c.name == "Beverly Diner" for c in res.candidates)
    assert any("osm.ch" in u for u in calls) and any("kumi" in u for u in calls)
    assert any("not JSON" in e for e in res.errors)
