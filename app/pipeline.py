"""Campaign execution: scope -> discovery -> dedupe -> signals -> score -> store.

This is the seam the product was missing. `app/sources/` can find businesses and
`app/scoring.py` can judge a lead, but nothing joined them to a campaign, a
radius, or a database row.

Invariants this module is responsible for:

  * **One run, one record.** Every attempt writes a `campaign_runs` row before it
    starts work and finishes it even when a provider throws, so "no prospects
    found" is always explainable.
  * **Scope is never silently narrowed.** `geo.resolve()` may report caveats;
    they are copied verbatim onto the run and returned to the caller. If the
    requested disc could not be fully searched, the run says so.
  * **Operator data is never overwritten.** A business we already know keeps its
    curated fields; discovery only fills blanks and refreshes provenance.
  * **Prospects are only as good as their evidence.** Signals are collected
    before scoring, so a score is a function of facts, never of hope.
  * **Re-running is safe.** `campaign_prospects` is unique per (campaign,
    business); a refresh updates the score in place and keeps the operator's
    status.
"""

from __future__ import annotations

import json
import time
import math

from . import db, geo, signals as signalmod, taxonomy
from .prospect_score import score_prospect
from .sources import registry
from .sources.base import SearchContext

STAGE_LABELS = {
    "scope": "Resolving search area",
    "discover": "Searching for businesses",
    "dedupe": "Matching against existing records",
    "signals": "Collecting evidence",
    "score": "Scoring prospects",
    "save": "Saving results",
}

# Discovery over-fetch: a run must still be able to fill `max_prospects` after
# exclusions, out-of-radius rows and duplicates are removed.
OVERFETCH = 3.0


def _loads(value, default):
    if not value:
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except Exception:
        return default


def _dumps(value) -> str:
    return json.dumps(value, separators=(",", ":"), default=str)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _progress(conn, campaign_id: str, stage: str, note: str, pct: int, **extra) -> None:
    payload = {"stage": stage, "stage_label": STAGE_LABELS.get(stage, stage), "note": note[:300],
               "pct": max(0, min(100, int(pct))), "at": _now()}
    payload.update(extra)
    try:
        conn.execute("UPDATE campaigns SET progress=?, updated_at=? WHERE id=?",
                     (_dumps(payload), _now(), campaign_id))
        conn.commit()
    except Exception:
        conn.rollback()


def _close_km(lat1, lng1, lat2, lng2, km) -> bool:
    """Rough equirectangular distance; accurate to metres at this latitude."""
    dlat = abs(lat1 - lat2)
    dlng = abs(lng1 - lng2) * math.cos(math.radians((lat1 + lat2) / 2))
    return math.hypot(dlat, dlng) * 111.0 <= km


def find_business(conn, row: dict) -> str | None:
    """Locate an existing businesses row by strongest available identity.

    Domain beats name+city beats name alone: two "Bob's Plumbing" in different
    towns are different companies, and an aggregator listing with the right name
    and the wrong town must not inherit the wrong address.
    """
    domain = (row.get("domain") or "").strip().lower()
    if domain:
        cur = conn.execute("SELECT id FROM businesses WHERE lower(domain)=? LIMIT 1", (domain,))
        hit = cur.fetchone()
        if hit:
            return hit[0]
    name = (row.get("name") or "").strip()
    if not name:
        return None
    norm = db.norm_company(name)
    city = (row.get("city") or "").strip().lower()
    postal = (row.get("postal_code") or "").strip()
    lat = row.get("latitude")
    lng = row.get("longitude")
    if city or postal:
        cur = conn.execute(
            "SELECT id, name, latitude, longitude FROM businesses WHERE lower(city)=? OR postal_code=?",
            (city, postal))
        for r in cur.fetchall():
            if db.norm_company(r[1]) != norm:
                continue
            # Same name in the same town is normally the same business, but a
            # chain can have two branches one block apart. When both rows carry
            # coordinates, confirm proximity before collapsing them.
            if (lat is not None and lng is not None
                    and r[2] is not None and r[3] is not None):
                if _close_km(lat, lng, float(r[2]), float(r[3]), 0.3):
                    return r[0]
                continue
            return r[0]
    # No city/postal to scope by. A bare name match is not enough (chains share
    # a name), so collapse only on coordinate proximity: an OSM node + way +
    # relation of one place land within metres of themselves.
    if lat is not None and lng is not None:
        cur = conn.execute(
            "SELECT id, name, latitude, longitude FROM businesses"
            " WHERE latitude IS NOT NULL AND longitude IS NOT NULL")
        for r in cur.fetchall():
            if (db.norm_company(r[1]) == norm
                    and r[2] is not None and r[3] is not None
                    and _close_km(lat, lng, float(r[2]), float(r[3]), 0.3)):
                return r[0]
    return None


def upsert_business(conn, row: dict) -> tuple[str, bool]:
    """Insert a discovered business, or fill blanks on the one we already have.

    Returns (business_id, created).
    """
    existing = find_business(conn, row)
    now = _now()
    if existing:
        cur = conn.execute("SELECT * FROM businesses WHERE id=?", (existing,))
        old = cur.fetchone()
        if old:
            cols = [d[0] for d in cur.description]
            old = dict(zip(cols, old))
            fill = {}
            for key, value in row.items():
                if key in ("id", "created_at", "updated_at", "source", "source_ref"):
                    continue
                if value in (None, "", 0) and key != "review_count":
                    continue
                if old.get(key) in (None, "", 0):
                    fill[key] = value
            # Provenance always refreshes: it answers "who told us this and when".
            fill.update(source=row.get("source") or old.get("source"),
                        source_ref=row.get("source_ref") or old.get("source_ref"),
                        fetched_at=row.get("fetched_at"), updated_at=now)
            if fill.get("domain") is None:
                fill.pop("domain", None)
            sets = ", ".join(f"{k}=?" for k in fill)
            conn.execute(f"UPDATE businesses SET {sets} WHERE id=?", (*fill.values(), existing))
            return existing, False
    bid = db.new_id()
    row = dict(row)
    row.pop("id", None)
    row["id"] = bid
    row["created_at"] = now
    row["updated_at"] = now
    cols = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    conn.execute(f"INSERT INTO businesses ({cols}) VALUES ({marks})", tuple(row.values()))
    return bid, True


def resolve_scope(conn, campaign: dict, client: dict | None) -> dict:
    """Campaign scope, falling back to the client's own location and flagging it."""
    scope = _loads(campaign.get("scope"), {}) or {}
    radius = float(campaign.get("radius_mi") or scope.get("radius_mi") or 25)
    if scope.get("centers"):
        scope["radius_mi"] = radius
        return scope
    kind = (scope.get("kind") or "city").lower()
    if kind in ("nationwide", "states", "polygon") or scope.get("states"):
        return geo.resolve(conn, kind=kind, value=scope.get("value") or "",
                           states=scope.get("states") or [], radius_mi=radius,
                           polygon=scope.get("polygon") or [],
                           label=scope.get("label") or "")
    value = scope.get("value") or ""
    lat = scope.get("lat")
    lng = scope.get("lng")
    if not value and lat is None:
        centre = geo.default_center(client, conn) if client else None
        if centre:
            scope = dict(scope, lat=centre["lat"], lng=centre["lng"],
                         label=centre.get("label") or "client location",
                         note="centre defaulted to the client's own address")
        else:
            scope = dict(scope, value=(client or {}).get("city") or "", label="client city")
            value = scope["value"]
    return geo.resolve(conn, kind=scope.get("kind") or "city", value=value, radius_mi=radius,
                       lat=lat, lng=lng, label=scope.get("label") or "")


def _excluded(campaign: dict, business: dict) -> str:
    exc = _loads(campaign.get("exclusions"), {})
    if not exc:
        return ""
    if business.get("id") in set(exc.get("business_ids") or []):
        return "excluded by the operator"
    domain = (business.get("domain") or "").lower()
    if domain and domain in {d.lower() for d in (exc.get("domains") or [])}:
        return f"domain {domain} excluded"
    norm = db.norm_company(business.get("name"))
    if norm and norm in {db.norm_company(n) for n in (exc.get("names") or [])}:
        return "name excluded by the operator"
    cat = business.get("category") or ""
    if cat and cat in set(exc.get("industries") or []):
        return f"industry {taxonomy.label(cat)} excluded"
    return ""


def run_campaign(conn, campaign: dict, *, service_fit: list[dict] | None = None,
                 client: dict | None = None, profile: dict | None = None,
                 budget_seconds: float = 600.0) -> dict:
    """Execute one discovery run for a campaign. Commits as it goes."""
    from .config import get_settings
    settings = get_settings()

    cid = campaign["id"]
    wsid = campaign["workspace_id"]
    started = time.time()
    run_id = db.new_id()
    now = _now()
    conn.execute(
        "INSERT INTO campaign_runs (id, campaign_id, workspace_id, status, started_at, providers, stats)"
        " VALUES (?,?,?,?,?,?,?)",
        (run_id, cid, wsid, "running", now, _dumps({}), _dumps({})))
    conn.execute("UPDATE campaigns SET status='running', last_run_at=?, last_run_id=?, updated_at=? WHERE id=?",
                 (now, run_id, now, cid))
    conn.commit()

    stats = {"raw": 0, "deduped": 0, "filtered": 0, "scored": 0, "kept": 0, "signals": 0,
             "created": 0, "excluded": 0}
    limitations: list[str] = []
    notes: list[str] = []
    report: dict = {}
    scope: dict = {}
    error = ""

    try:
        # ---- 1. scope --------------------------------------------------
        _progress(conn, cid, "scope", "resolving the requested search area", 3)
        scope = resolve_scope(conn, campaign, client)
        for c in scope.get("caveats") or []:
            if c not in limitations:
                limitations.append(c)
        if scope.get("note"):
            notes.append(scope["note"])
        if not scope.get("centers"):
            limitations.append("no search centre could be resolved, so no search was run")
            raise RuntimeError("empty scope")

        cats = [c for c in (_loads(campaign.get("industries"), []) or []) if c in taxonomy.CATEGORIES]
        if not cats and service_fit:
            cats = [f["key"] for f in service_fit[:6]]
        if not cats:
            limitations.append(
                "no target industries were selected and none could be inferred from the client profile; "
                "the search fell back to the provider's generic establishment categories")
        services = _loads(campaign.get("services"), []) or []
        keywords = [s if isinstance(s, str) else str(s.get("name", "")) for s in services][:8]

        depth = (campaign.get("search_depth") or "standard").lower()
        limit = int(campaign.get("max_prospects") or 50)
        fetch_cap = max(int(limit * OVERFETCH), 60)

        # ---- 2. discovery ----------------------------------------------
        _progress(conn, cid, "discover", f"searching {geo.describe(scope)} for {len(cats)} categor{'y' if len(cats)==1 else 'ies'}", 8)
        ctx = SearchContext(conn=conn, scope=scope, categories=cats, limit=fetch_cap,
                            keywords=keywords, depth=depth,
                            deadline_s=time.time() + max(30.0, budget_seconds * 0.55),
                            progress=lambda note, pct: _progress(
                                conn, cid, "discover", note, 8 + int(max(0, pct) * 0.35)))
        preferred = _loads(campaign.get("providers"), []) or []
        pref = preferred[0] if isinstance(preferred, list) and len(preferred) == 1 else "auto"
        if isinstance(preferred, str) and preferred:
            pref = preferred
        candidates, report = registry.run_sources(ctx, pref)
        stats["raw"] = len(candidates)
        limitations.extend(report.get("limitations") or [])
        for s in report.get("skipped") or []:
            if str(s.get("reason", "")).startswith("not selected for this campaign"):
                continue  # an operator choice is not a coverage limitation
            limitations.append(f"{s['label']} not used: {s['reason']}")
        for e in report.get("errors") or []:
            notes.append(f"provider error - {e}")
        _progress(conn, cid, "discover", f"{len(candidates)} businesses returned", 45,
                  found=len(candidates))

        # ---- 3. dedupe + store -----------------------------------------
        _progress(conn, cid, "dedupe", "matching businesses against existing records", 50)
        rows: list[dict] = []
        seen_ids: set[str] = set()
        for cand in candidates:
            row = cand.as_row()
            if not row.get("category"):
                key, why = taxonomy.classify(row["name"], cand.provider_types)
                if key:
                    row["category"] = key
                    row["category_group"] = taxonomy.group_of(key)
            if not row.get("category_group") and row.get("category"):
                row["category_group"] = taxonomy.group_of(row["category"])
            bid, created = upsert_business(conn, row)
            if bid in seen_ids:
                stats["deduped"] += 1
                continue
            seen_ids.add(bid)
            if created:
                stats["created"] += 1
            cur = conn.execute("SELECT * FROM businesses WHERE id=?", (bid,))
            cols = [d[0] for d in cur.description]
            full = dict(zip(cols, cur.fetchone()))
            reason = _excluded(campaign, full)
            if reason:
                stats["excluded"] += 1
                continue
            dist = geo.distance_to_scope(scope, full.get("latitude"), full.get("longitude"))
            in_area = geo.in_scope(scope, full.get("latitude"), full.get("longitude"))
            if not in_area and full.get("latitude") is not None:
                stats["filtered"] += 1
                continue
            full["_distance"] = dist
            rows.append(full)
        conn.commit()

        # ---- 4. signals -------------------------------------------------
        search_key = getattr(settings, "search_api_key", "") or ""
        budget = [max(4, int(getattr(settings, "max_discovery_queries", 24)))]
        depth = (campaign.get("search_depth") or "standard").lower()
        audit_cap = {"quick": 0, "standard": 40, "deep": 90}.get(depth, 40)
        siblings = rows if len(rows) <= 400 else rows[:400]
        collected: dict[str, list[dict]] = {}
        for i, b in enumerate(rows):
            if audit_cap and i >= audit_cap:
                notes.append(f"evidence collection stopped after {audit_cap} prospects at {depth} depth; "
                             "the remainder are scored on provider data only")
                break
            got, why = signalmod.collect(conn, b, depth=depth, siblings=siblings,
                                         search_key=search_key, budget=budget)
            collected[b["id"]] = got
            notes.extend(w for w in why if w not in notes)
            if i % 5 == 0:
                _progress(conn, cid, "signals", f"evidence for {i + 1}/{len(rows)} prospects", 50 + int(35 * i / max(1, len(rows))),
                          found=len(rows))
        stats["signals"] = sum(len(v) for v in collected.values())
        _progress(conn, cid, "signals", f"{stats['signals']} evidence-backed signals", 85)

        # ---- 5. score + store ------------------------------------------
        fit_map: dict[str, dict] = {}
        for f in (service_fit or []):
            if isinstance(f, dict) and f.get("key"):
                fit_map[f["key"]] = f
        min_score = int(campaign.get("min_score") or 0)
        scored: list[tuple[int, dict, dict]] = []
        for b in rows:
            sigs = collected.get(b["id"], [])
            has_contact = _has_contact(conn, b["id"])
            result = score_prospect(b, campaign=campaign, distance_mi=b.get("_distance"),
                                    signals=sigs, service_fit=fit_map, has_contact=has_contact)
            stats["scored"] += 1
            scored.append((result["score"], b, {"result": result, "signals": sigs}))
        scored.sort(key=lambda t: (-t[0], (t[1].get("name") or "").lower()))

        kept = 0
        for score, b, payload in scored:
            if kept >= limit or score < min_score:
                continue
            _store_prospect(conn, cid, wsid, b, score, payload["result"], payload["signals"], campaign)
            kept += 1
        conn.commit()
        stats["kept"] = kept
        if len(scored) and kept < min(limit, len(scored)):
            below = sum(1 for s, _b, _p in scored if s < min_score)
            if below:
                limitations.append(
                    f"{below} businesses scored below the campaign's {min_score}-point minimum and were not added; "
                    "lower the minimum to see them")

        _progress(conn, cid, "save", f"{kept} prospects stored", 100, found=len(candidates), kept=kept)
        status = "done"
    except Exception as exc:  # noqa: BLE001 - the run record must survive anything
        error = f"{type(exc).__name__}: {exc}"
        status = "partial" if stats.get("raw") else "error"

    finished = _now()
    provider_report = {}
    for s in report.get("sources") or []:
        provider_report[s["name"]] = s
    conn.execute(
        "UPDATE campaign_runs SET status=?, finished_at=?, providers=?, stats=?, limitations=?, error=? WHERE id=?",
        (status, finished, _dumps(provider_report), _dumps(stats),
         _dumps((limitations + notes)[:40]), error[:800] or None, run_id))
    conn.execute("UPDATE campaigns SET status=?, progress=?, updated_at=? WHERE id=?",
                 (("done" if status == "done" else "error"), _dumps(
                     {"stage": "done" if status == "done" else "error",
                      "stage_label": "Finished" if status == "done" else "Run failed",
                      "note": error[:280] or f"{stats['kept']} prospects stored",
                      "pct": 100, "kept": stats["kept"], "found": stats["raw"], "at": finished}), finished, cid))
    conn.execute("INSERT INTO usage_events (id, workspace_id, kind, qty, meta, created_at) VALUES (?,?,?,?,?,?)",
                 (db.new_id(), wsid, "discovery", max(1, int(report.get("requests") or 0)),
                  _dumps({"campaign_id": cid, "run_id": run_id, "providers": list(provider_report)}), finished))
    conn.commit()

    return {"run_id": run_id, "status": status, "stats": stats, "limitations": limitations + notes,
            "error": error, "elapsed_s": round(time.time() - started, 1),
            "providers": provider_report,
            "scope": geo.describe(scope) if scope.get("centers") else ""}


def _has_contact(conn, business_id: str) -> bool:
    try:
        cur = conn.execute("SELECT 1 FROM contacts WHERE business_id=? AND email IS NOT NULL AND email<>'' LIMIT 1",
                           (business_id,))
        return cur.fetchone() is not None
    except Exception:
        return False


def _store_prospect(conn, campaign_id: str, wsid: str, business: dict, score: int,
                    result: dict, sigs: list[dict], campaign: dict) -> None:
    now = _now()
    cur = conn.execute("SELECT id, status FROM campaign_prospects WHERE campaign_id=? AND business_id=?",
                       (campaign_id, business["id"]))
    hit = cur.fetchone()
    if hit:
        # Keep the operator's status; scores and evidence are refreshed.
        conn.execute(
            "UPDATE campaign_prospects SET distance_mi=?, score=?, classification=?, confidence=?,"
            " breakdown=?, signal_count=?, updated_at=? WHERE id=?",
            (business.get("_distance"), score, result["classification"], result["confidence"],
             _dumps(result["breakdown"]), len(sigs), now, hit[0]))
        pid = hit[0]
    else:
        pid = db.new_id()
        conn.execute(
            "INSERT INTO campaign_prospects (id, campaign_id, workspace_id, business_id, category, source,"
            " distance_mi, score, classification, confidence, breakdown, signal_count, status, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, campaign_id, wsid, business["id"], business.get("category"), business.get("source"),
             business.get("_distance"), score, result["classification"], result["confidence"],
             _dumps(result["breakdown"]), len(sigs), "new", now, now))

    for s in sigs:
        dup = conn.execute(
            "SELECT 1 FROM lead_signals WHERE campaign_id=? AND business_id=? AND kind=? AND substr(evidence,1,120)=?",
            (campaign_id, business["id"], s["kind"], s["evidence"][:120])).fetchone()
        if dup:
            continue
        conn.execute(
            "INSERT INTO lead_signals (id, workspace_id, client_business_id, business_id, campaign_id, kind,"
            " title, detail, evidence, source_url, origin, confidence, weight, observed_at, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (db.new_id(), wsid, campaign.get("client_business_id"), business["id"], campaign_id,
             s["kind"], s["title"], s.get("detail"), s["evidence"], s["source_url"], s["origin"],
             s["confidence"], s["weight"], s["observed_at"], now))
