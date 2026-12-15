"""Discovery must collapse OSM node+way+relation duplicates of one business."""

from app import db, pipeline


def _row(name, lat, lng, **kw):
    r = {
        "name": name,
        "latitude": lat,
        "longitude": lng,
        "source": "osm",
        "source_ref": f"osm:node/{abs(hash(name)) % 10**9}",
    }
    r.update(kw)
    return r


def test_same_name_same_coords_collapse_to_one_business():
    db.init_db()
    conn = db.connect()
    try:
        bid1, created1 = pipeline.upsert_business(conn, _row("Subway", 39.5480, -81.6390))
        # ~15 m away and a different OSM id: still the same physical place.
        bid2, created2 = pipeline.upsert_business(
            conn, _row("Subway", 39.5481, -81.6391, source_ref="osm:way/99"))
        assert created1 is True
        assert created2 is False
        assert bid1 == bid2
    finally:
        conn.close()


def test_same_name_far_apart_are_different_businesses():
    db.init_db()
    conn = db.connect()
    try:
        bid1, _ = pipeline.upsert_business(conn, _row("Subway", 39.5480, -81.6390))
        # ~2 km north: a different branch, not a duplicate.
        bid2, created2 = pipeline.upsert_business(conn, _row("Subway", 39.5660, -81.6390))
        assert created2 is True
        assert bid1 != bid2
    finally:
        conn.close()
