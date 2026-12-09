"""The Discovery surface: campaigns, runs, and the prospects they produce.

This is the HTTP face of `app.pipeline`. Before it existed the app could score a
business (`app.scoring`) and talk to the world (`app.sources`) but there was no
way for an operator to say "search this area for these industries and show me
what you found". The routes here are deliberately thin: they validate input,
resolve the geography up front (so the operator sees coverage *before* spending
money), hand the work to `pipeline.run_campaign`, and read the results back out.

Three rules are enforced here rather than in the UI, because a UI can be
bypassed:

1. **Coverage is shown before it is spent.** `POST /scope-preview` resolves the
   same scope the run will use and returns the caveats verbatim. If the search
   area cannot be covered completely, the operator learns that before the run.
2. **A run is a background job.** The request returns a run id immediately and
   the UI polls `GET /runs/{id}`. No operator waits on one long HTTP request.
3. **Every prospect carries its evidence.** `GET /prospects/{id}` returns the
   score breakdown, the source of each fact, and the signals with their
   verbatim quote and URL - because a score nobody can audit is a guess.
"""
from __future__ import annotations

import csv
import io
import json
import threading
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from .db import connect, new_id, utcnow
from . import db, enrich, geo, pipeline, taxonomy
from .sources import enrich_registry, registry as sources_registry

router = APIRouter(prefix="/api/discovery", tags=["discovery"])

RADII = [5, 10, 25, 50, 75, 100, 150, 250, 500]
SCOPES = {"city", "zip", "county", "state", "states", "nationwide", "polygon", "point"}
DEPTHS = {"quick", "standard", "deep"}
PROSPECT_STATUSES = {"new", "qualified", "rejected", "promoted"}
# The CRM vocabulary the brief asks for, plus the two values the existing leads
# screen already wrote ("replied", "unfit") so old rows keep validating.
CLIENT_STATUSES = {"new", "researching", "qualified", "contacted", "followup", "meeting",
                   "proposal", "won", "lost", "not_interested", "replied", "unfit"}

# One discovery run per workspace at a time. Two concurrent runs would double
# provider spend and race on `campaign_prospects`, so the second request is told
# to wait rather than silently queued.
_RUNS: dict[str, threading.Thread] = {}
_LOCK = threading.Lock()


def _row(cur) -> dict | None:
    r = cur.fetchone()
    if r is None:
        return None
    return dict(zip([d[0] for d in cur.description], r))


def _rows(cur) -> list[dict]:
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def _loads(value: Any, default: Any) -> Any:
    if value in (None, ""):
        return default
    if isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _campaign(conn, cid: str) -> dict:
    cur = conn.execute("SELECT * FROM campaigns WHERE id=?", (cid,))
    row = _row(cur)
    if not row:
        raise HTTPException(404, "campaign not found")
    row["services"] = _loads(row.get("services"), []) or []
    row["industries"] = _loads(row.get("industries"), []) or []
    row["scope"] = _loads(row.get("scope"), {}) or {}
    row["exclusions"] = _loads(row.get("exclusions"), {}) or {}
    row["providers"] = _loads(row.get("providers"), []) or []
    row["progress"] = _loads(row.get("progress"), {}) or {}
    return row


class ScopeIn(BaseModel):
    kind: str = Field("city", description="city | zip | county | state | states | nationwide | polygon | point")
    value: str = ""
    states: list[str] = []
    polygon: list[list[float]] = []
    lat: float | None = None
    lng: float | None = None
    label: str = ""
    radius_mi: int = 25


class CampaignIn(BaseModel):
    name: str = ""
    client_business_id: str = ""
    services: list[str] = []
    industries: list[str] = []
    scope: ScopeIn = ScopeIn()
    exclusions: dict = {}
    min_score: int = Field(60, ge=0, le=100)
    max_prospects: int = Field(50, ge=1, le=500)
    search_depth: str = "standard"
    providers: list[str] = []


class CampaignPatch(BaseModel):
    name: str | None = None
    services: list[str] | None = None
    industries: list[str] | None = None
    scope: ScopeIn | None = None
    exclusions: dict | None = None
    min_score: int | None = None
    max_prospects: int | None = None
    search_depth: str | None = None
    providers: list[str] | None = None
    status: str | None = None


class ProspectPatch(BaseModel):
    status: str | None = None
    notes: str | None = None


def _workspace(conn) -> dict:
    cur = conn.execute("SELECT * FROM workspaces ORDER BY created_at LIMIT 1")
    ws = _row(cur)
    if not ws:
        raise HTTPException(409, "no workspace exists yet - finish onboarding first")
    return ws


def _check_scope(s: ScopeIn) -> None:
    if s.kind not in SCOPES:
        raise HTTPException(422, f"unknown scope kind '{s.kind}'")
    if s.kind in ("city", "zip", "county", "state") and not (s.value or "").strip():
        raise HTTPException(422, f"a {s.kind} scope needs a value")
    if s.kind == "states" and not s.states:
        raise HTTPException(422, "a multi-state scope needs at least one state")
    if s.kind == "point" and (s.lat is None or s.lng is None):
        raise HTTPException(422, "a point scope needs latitude and longitude")
    if s.radius_mi <= 0:
        raise HTTPException(422, "radius must be greater than zero")


# --------------------------------------------------------------------------- #
# geography
# --------------------------------------------------------------------------- #
@router.get("/scope-options")
def scope_options():
    """What the operator may choose. Served from the app so the UI cannot drift."""
    return {
        "radii": RADII,
        "kinds": [
            {"key": "city", "label": "City or town", "hint": "e.g. Columbus, OH"},
            {"key": "zip", "label": "ZIP code", "hint": "e.g. 43050"},
            {"key": "county", "label": "County", "hint": "e.g. Knox County, OH"},
            {"key": "state", "label": "State", "hint": "e.g. OH"},
            {"key": "states", "label": "Multiple states", "hint": "pick the states to sweep"},
            {"key": "nationwide", "label": "Nationwide", "hint": "state-by-state sweep"},
            {"key": "point", "label": "A point on the map", "hint": "lat/lng"},
            {"key": "polygon", "label": "Drawn area", "hint": "search is a circle around it"},
        ],
        "depths": [
            {"key": "quick", "label": "Quick",
             "hint": "provider data only - no website checks, no buying signals from the web"},
            {"key": "standard", "label": "Standard",
             "hint": "adds one website check per prospect (HTTPS, reachable, mobile-ready)"},
            {"key": "deep", "label": "Deep",
             "hint": "adds search-provider evidence for hiring and expansion; slowest, highest cost"},
        ],
        "providers": sources_registry.describe(),
        "states": sorted(geo.STATE_CENTROIDS, key=lambda k: geo.STATE_CENTROIDS[k][2]),
        "industries": [{"key": k, "label": taxonomy.label(k), "group": taxonomy.group_of(k)}
                       for k in taxonomy.keys()],
    }


@router.post("/scope-preview")
def scope_preview(body: ScopeIn):
    """Resolve a scope and report its coverage - before any provider is billed."""
    _check_scope(body)
    conn = db.connect()
    try:
        scope = geo.resolve(conn, kind=body.kind, value=body.value, states=body.states,
                            radius_mi=body.radius_mi, lat=body.lat, lng=body.lng,
                            polygon=body.polygon, label=body.label)
    finally:
        conn.close()
    return {
        "label": scope.get("label") or body.label,
        "centers": len(scope.get("centers") or []),
        "caveats": scope.get("caveats") or [],
        "note": scope.get("note") or "",
        "summary": geo.describe(scope) if scope.get("centers") else "nothing could be resolved",
        "ok": bool(scope.get("centers")),
        "scope": scope,
    }


# --------------------------------------------------------------------------- #
# enrichment providers
# --------------------------------------------------------------------------- #
@router.get("/enrichment/providers")
def enrichment_providers():
    """Report every enrichment provider's status verbatim - before any is billed.

    Discovery has had this guarantee since LR-01; enrichment had none, so an
    operator could not tell "no email found" from "the email finder is off".
    """
    return enrich_registry.coverage()


# Which stored provenance values each provider is allowed to be credited with.
# A contact written by the built-in extractor records `source='website'` next to
# the address and `phone_source` in ('tel_link', 'website_text') next to the
# number (see db/schema.sql). A provider that is not listed here still runs and
# still writes contacts; it is simply never credited with a find, because the
# ledger cannot prove it produced one. Credits are therefore conservative:
# a find nobody can attribute counts toward coverage but toward no provider.
PROVIDER_CREDITS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "website": (("website",), ("tel_link", "website_text")),
}

# The partition of every prospect. `both` is a bucket, not a double count, so
# the four bucket counts always add up to the total and the percentages always
# add up to 100. Reporting `with_email + with_phone + neither` would look right
# and quietly over-count every prospect that has both.
BUCKETS = ("email_only", "phone_only", "both", "neither")


def _scope_where(workspace_id: str, campaign_id: str) -> tuple[str, tuple]:
    """The SQL predicate that selects the prospects in scope, plus its params.

    Scope is one workspace (the app has exactly one) and, when the operator
    asks, a single campaign.
    """
    sql = "c.workspace_id=?"
    params: list[Any] = [workspace_id]
    if campaign_id:
        sql += " AND p.campaign_id=?"
        params.append(campaign_id)
    return sql, tuple(params)


def _coverage_counts(conn, where: str, params: tuple) -> dict:
    """Count prospects by contactability, and split `neither` by whether we looked.

    A prospect whose business was never enriched and one whose site was read and
    printed nothing are both uncontactable, but they call for opposite actions
    (run enrichment vs. accept the gap), so `neither` carries that split.
    """
    row = _row(conn.execute(
        "SELECT COUNT(*) AS prospects,"
        " SUM(CASE WHEN EXISTS(SELECT 1 FROM contacts ct"
        "   WHERE ct.business_id=p.business_id AND ct.email IS NOT NULL AND TRIM(ct.email)<>'')"
        "   THEN 1 ELSE 0 END) AS with_email,"
        " SUM(CASE WHEN EXISTS(SELECT 1 FROM contacts ct"
        "   WHERE ct.business_id=p.business_id AND ct.phone IS NOT NULL AND TRIM(ct.phone)<>'')"
        "   THEN 1 ELSE 0 END) AS with_phone,"
        " SUM(CASE WHEN EXISTS(SELECT 1 FROM contacts ct"
        "   WHERE ct.business_id=p.business_id AND ct.email IS NOT NULL AND TRIM(ct.email)<>'')"
        "   AND EXISTS(SELECT 1 FROM contacts ct"
        "   WHERE ct.business_id=p.business_id AND ct.phone IS NOT NULL AND TRIM(ct.phone)<>'')"
        "   THEN 1 ELSE 0 END) AS with_both,"
        " SUM(CASE WHEN b.enrich_attempted_at IS NULL"
        "   AND NOT EXISTS(SELECT 1 FROM contacts ct WHERE ct.business_id=p.business_id)"
        "   THEN 1 ELSE 0 END) AS neither_unattempted"
        " FROM campaign_prospects p JOIN campaigns c ON c.id=p.campaign_id"
        " JOIN businesses b ON b.id=p.business_id"
        f" WHERE {where}", params)) or {}

    total = int(row.get("prospects") or 0)
    with_email = int(row.get("with_email") or 0)
    with_phone = int(row.get("with_phone") or 0)
    both = int(row.get("with_both") or 0)
    neither = total - with_email - with_phone + both
    buckets = {
        "email_only": with_email - both,
        "phone_only": with_phone - both,
        "both": both,
        "neither": neither,
    }
    return {
        "prospects": total,
        "with_email": with_email,
        "with_phone": with_phone,
        "with_both": both,
        "neither": neither,
        "neither_attempted": neither - int(row.get("neither_unattempted") or 0),
        "neither_unattempted": int(row.get("neither_unattempted") or 0),
        "buckets": buckets,
        "pct": _percentages(buckets, total),
    }


def _percentages(buckets: dict, total: int) -> dict:
    """Percentages that add up to exactly 100.0 when there are prospects.

    Rounding each bucket independently drifts (three thirds sum to 99.9), and a
    coverage block whose parts do not add up is a block an operator stops
    trusting. So the last bucket absorbs the residual instead.
    """
    if not total:
        return {name: 0.0 for name in BUCKETS}
    pct = {name: round(100.0 * buckets[name] / total, 1) for name in BUCKETS}
    residual = round(100.0 - sum(pct.values()), 1)
    if residual:
        biggest = max(BUCKETS, key=lambda name: buckets[name])
        pct[biggest] = round(pct[biggest] + residual, 1)
    return pct


def _provider_coverage(conn, where: str, params: tuple) -> list[dict]:
    """Every provider's status, plus how many prospects it can be credited for.

    `found` is `None` - not `0` - when the provider could not run. A provider
    that is switched off never looked, so reporting it as a 0% finding would
    blame the prospect for the provider's absence.
    """
    rows: list[dict] = []
    for provider in enrich_registry.describe():
        name = provider["name"]
        unavailable = provider["status"] == "unavailable"
        entry = {
            "name": name,
            "label": provider.get("label") or name,
            "enabled": bool(provider.get("enabled")),
            "status": provider["status"],
            "found": None,
            "unavailable_reason": "" if not unavailable else (provider.get("reason") or "unavailable"),
        }
        emails, phones = PROVIDER_CREDITS.get(name, ((), ()))
        if not unavailable:
            clauses = []
            args: list[Any] = []
            if emails:
                marks = ",".join("?" * len(emails))
                clauses.append(
                    "(ct.email IS NOT NULL AND TRIM(ct.email)<>''"
                    f" AND (ct.email_source IN ({marks}) OR ct.source IN ({marks})))"
                )
                args.extend(list(emails) * 2)
            if phones:
                marks = ",".join("?" * len(phones))
                clauses.append(
                    "(ct.phone IS NOT NULL AND TRIM(ct.phone)<>''"
                    f" AND ct.phone_source IN ({marks}))"
                )
                args.extend(phones)
            if clauses:
                got = _row(conn.execute(
                    "SELECT COUNT(DISTINCT p.id) AS n FROM campaign_prospects p"
                    " JOIN campaigns c ON c.id=p.campaign_id"
                    " JOIN contacts ct ON ct.business_id=p.business_id"
                    f" WHERE {where} AND ({' OR '.join(clauses)})",
                    params + tuple(args))) or {}
                entry["found"] = int(got.get("n") or 0)
            else:
                # Enabled and available, but no stored value can be traced to it,
                # so the honest answer is "nothing attributable", not a guess.
                entry["found"] = 0
        rows.append(entry)
    return rows


@router.get("/enrichment/coverage")
def enrichment_coverage(campaign_id: str = Query("", description="limit to one campaign")):
    """How many prospects are actually contactable - per campaign, per provider.

    The discovery stats used to answer this with one number
    (`contact_completeness`) that counted phone numbers only, so an operator
    could not tell "we have 40% coverage" from "the email finder is switched
    off". This returns the whole picture: the prospect partition (email only,
    phone only, both, neither), the same numbers per campaign, and every
    provider's status with its reason when it cannot run. Percentages are
    computed here, not in the browser, so the UI cannot drift from the ledger.
    """
    conn = db.connect()
    try:
        ws = _workspace(conn)
        where, params = _scope_where(ws["id"], campaign_id)
        if campaign_id:
            _campaign(conn, campaign_id)
        totals = _coverage_counts(conn, where, params)
        by_campaign = _rows(conn.execute(
            "SELECT c.id AS campaign_id, c.name, COUNT(*) AS prospects"
            " FROM campaign_prospects p JOIN campaigns c ON c.id=p.campaign_id"
            f" WHERE {where}"
            " GROUP BY c.id, c.name ORDER BY c.name", params))
        for row in by_campaign:
            row.update(_coverage_counts(conn, "c.workspace_id=? AND p.campaign_id=?",
                                        (ws["id"], row["campaign_id"])))
        providers = _provider_coverage(conn, where, params)
    finally:
        conn.close()

    contactable = totals["prospects"] - totals["neither"]
    return {
        "workspace_id": ws["id"],
        "campaign_id": campaign_id,
        "totals": totals,
        "contactable": contactable,
        "contactable_pct": round(100.0 * contactable / totals["prospects"], 1)
        if totals["prospects"] else 0.0,
        "by_campaign": by_campaign,
        "providers": providers,
    }


# --------------------------------------------------------------------------- #
# campaigns
# --------------------------------------------------------------------------- #
@router.get("/campaigns")
def list_campaigns():
    conn = db.connect()
    try:
        ws = _workspace(conn)
        rows = _rows(conn.execute(
            "SELECT c.*, (SELECT COUNT(*) FROM campaign_prospects p WHERE p.campaign_id=c.id) AS prospects,"
            " (SELECT COUNT(*) FROM campaign_prospects p WHERE p.campaign_id=c.id AND p.score>=75) AS high,"
            " (SELECT COUNT(*) FROM campaign_prospects p WHERE p.campaign_id=c.id AND p.status='promoted') AS promoted,"
            " cb.name AS client_name"
            " FROM campaigns c LEFT JOIN businesses cb ON cb.id=c.client_business_id"
            " WHERE c.workspace_id=? ORDER BY c.updated_at DESC", (ws["id"],)))
    finally:
        conn.close()
    for r in rows:
        for key, default in (("services", []), ("industries", []), ("scope", {}),
                             ("providers", []), ("progress", {})):
            r[key] = _loads(r.get(key), default) or default
    return {"campaigns": rows}


@router.post("/campaigns", status_code=201)
def create_campaign(body: CampaignIn):
    conn = db.connect()
    try:
        ws = _workspace(conn)
        if body.search_depth not in DEPTHS:
            raise HTTPException(422, f"unknown search depth '{body.search_depth}'")
        _check_scope(body.scope)
        client = None
        if body.client_business_id:
            client = _row(conn.execute("SELECT * FROM businesses WHERE id=?",
                                       (body.client_business_id,)))
            if not client:
                raise HTTPException(422, "the client business does not exist")
        else:
            # A campaign must know who it is selling for: outreach is written as
            # that company. Falling back to the workspace's first client beats
            # inventing an attribution.
            client = _row(conn.execute(
                "SELECT b.* FROM workspace_clients wc JOIN businesses b ON b.id=wc.business_id"
                " WHERE wc.workspace_id=? ORDER BY wc.created_at LIMIT 1", (ws["id"],)))
            if not client:
                raise HTTPException(422, "pick a client business - a campaign has to sell something")

        # Resolve the geography once, at create time: it is cached on the row so a
        # re-run costs no geocoding and the caveats are identical run to run.
        resolved = geo.resolve(conn, kind=body.scope.kind, value=body.scope.value,
                               states=body.scope.states, radius_mi=body.scope.radius_mi,
                               lat=body.scope.lat, lng=body.scope.lng,
                               polygon=body.scope.polygon, label=body.scope.label)
        if not resolved.get("centers"):
            raise HTTPException(422, "the search area could not be located - "
                                     + " ".join(resolved.get("caveats") or ["no centre found"]))
        scope = dict(resolved)
        scope.update(kind=body.scope.kind, value=body.scope.value, states=body.scope.states,
                     radius_mi=body.scope.radius_mi,
                     label=resolved.get("label") or body.scope.label or body.scope.value)

        # Industries that do not exist in the taxonomy are refused rather than
        # stored: a campaign searching for a category nothing can return looks
        # like "no prospects in this market" when it is a typo.
        unknown = [k for k in body.industries if k not in taxonomy.CATEGORIES]
        if unknown:
            raise HTTPException(422, f"unknown industries: {', '.join(sorted(unknown))}")

        cid = db.new_id()
        now = db.utcnow()
        name = (body.name or "").strip() or (
            f"{' / '.join(taxonomy.label(k) for k in body.industries[:2]) or 'Discovery'}"
            f" - {scope.get('label') or body.scope.value}")
        conn.execute(
            "INSERT INTO campaigns (id, workspace_id, client_business_id, name, services, industries,"
            " radius_mi, scope, exclusions, min_score, max_prospects, search_depth, providers, status,"
            " progress, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (cid, ws["id"], client["id"], name,
             json.dumps(body.services), json.dumps(body.industries), body.scope.radius_mi,
             json.dumps(scope), json.dumps(body.exclusions), body.min_score, body.max_prospects,
             body.search_depth, json.dumps(body.providers), "draft",
             json.dumps({"stage": "draft", "note": "not run yet", "pct": 0}), now, now))
        conn.commit()
        return {"id": cid, "campaign": _campaign(conn, cid)}
    finally:
        conn.close()


@router.get("/campaigns/{cid}")
def get_campaign(cid: str):
    conn = db.connect()
    try:
        c = _campaign(conn, cid)
        c["runs"] = _rows(conn.execute(
            "SELECT * FROM campaign_runs WHERE campaign_id=? ORDER BY started_at DESC LIMIT 10", (cid,)))
        for r in c["runs"]:
            for key in ("providers", "stats", "limitations"):
                r[key] = _loads(r.get(key), []) or ({} if key == "providers" else [])
        c["counts"] = _row(conn.execute(
            "SELECT COUNT(*) AS total,"
            " SUM(CASE WHEN score>=75 THEN 1 ELSE 0 END) AS high,"
            " SUM(CASE WHEN score>=60 AND score<75 THEN 1 ELSE 0 END) AS qualified,"
            " SUM(CASE WHEN signal_count>0 THEN 1 ELSE 0 END) AS with_signals,"
            " AVG(score) AS avg_score"
            " FROM campaign_prospects WHERE campaign_id=?", (cid,))) or {}
        c["client"] = _row(conn.execute(
            "SELECT id, name, domain, website, city, state FROM businesses WHERE id=?",
            (c["client_business_id"],)))
        return c
    finally:
        conn.close()


@router.patch("/campaigns/{cid}")
def update_campaign(cid: str, body: CampaignPatch):
    conn = db.connect()
    try:
        c = _campaign(conn, cid)
        sets: dict[str, Any] = {}
        if body.name is not None:
            sets["name"] = body.name.strip() or c["name"]
        if body.services is not None:
            sets["services"] = json.dumps(body.services)
        if body.industries is not None:
            unknown = [k for k in body.industries if k not in taxonomy.CATEGORIES]
            if unknown:
                raise HTTPException(422, f"unknown industries: {', '.join(sorted(unknown))}")
            sets["industries"] = json.dumps(body.industries)
        if body.scope is not None:
            _check_scope(body.scope)
            resolved = geo.resolve(conn, kind=body.scope.kind, value=body.scope.value,
                                   states=body.scope.states, radius_mi=body.scope.radius_mi,
                                   lat=body.scope.lat, lng=body.scope.lng,
                                   polygon=body.scope.polygon, label=body.scope.label)
            if not resolved.get("centers"):
                raise HTTPException(422, "the search area could not be located")
            resolved.update(kind=body.scope.kind, value=body.scope.value,
                            states=body.scope.states, radius_mi=body.scope.radius_mi,
                            label=resolved.get("label") or body.scope.label or body.scope.value)
            sets["scope"] = json.dumps(resolved)
            sets["radius_mi"] = body.scope.radius_mi
        if body.exclusions is not None:
            sets["exclusions"] = json.dumps(body.exclusions)
        if body.min_score is not None:
            sets["min_score"] = max(0, min(100, body.min_score))
        if body.max_prospects is not None:
            sets["max_prospects"] = max(1, min(500, body.max_prospects))
        if body.search_depth is not None:
            if body.search_depth not in DEPTHS:
                raise HTTPException(422, f"unknown search depth '{body.search_depth}'")
            sets["search_depth"] = body.search_depth
        if body.providers is not None:
            sets["providers"] = json.dumps(body.providers)
        if body.status is not None:
            if body.status not in {"draft", "running", "paused", "done", "error"}:
                raise HTTPException(422, f"unknown status '{body.status}'")
            sets["status"] = body.status
        if not sets:
            return {"id": cid, "updated": 0}
        sets["updated_at"] = db.utcnow()
        conn.execute(f"UPDATE campaigns SET {', '.join(f'{k}=?' for k in sets)} WHERE id=?",
                     (*sets.values(), cid))
        conn.commit()
        return {"id": cid, "updated": len(sets) - 1, "campaign": _campaign(conn, cid)}
    finally:
        conn.close()


@router.post("/campaigns/{cid}/duplicate", status_code=201)
def duplicate_campaign(cid: str):
    conn = db.connect()
    try:
        c = _campaign(conn, cid)
        new = db.new_id()
        now = db.utcnow()
        conn.execute(
            "INSERT INTO campaigns (id, workspace_id, client_business_id, name, services, industries,"
            " radius_mi, scope, exclusions, min_score, max_prospects, search_depth, providers, status,"
            " progress, refresh_of, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (new, c["workspace_id"], c["client_business_id"], f"{c['name']} (copy)",
             json.dumps(c["services"]), json.dumps(c["industries"]), c["radius_mi"],
             json.dumps(c["scope"]), json.dumps(c["exclusions"]), c["min_score"],
             c["max_prospects"], c["search_depth"], json.dumps(c["providers"]), "draft",
             json.dumps({"stage": "draft", "note": "not run yet", "pct": 0}), cid, now, now))
        conn.commit()
        return {"id": new}
    finally:
        conn.close()


@router.delete("/campaigns/{cid}")
def delete_campaign(cid: str):
    """Delete a campaign and its run history. Prospects/businesses stay: the
    companies are real, only this campaign's interest in them goes away."""
    conn = db.connect()
    try:
        _campaign(conn, cid)
        conn.execute("DELETE FROM campaign_prospects WHERE campaign_id=?", (cid,))
        conn.execute("DELETE FROM campaign_runs WHERE campaign_id=?", (cid,))
        conn.execute("DELETE FROM campaigns WHERE id=?", (cid,))
        conn.commit()
        return {"deleted": cid}
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# runs
# --------------------------------------------------------------------------- #
def _worker(cid: str, budget: float) -> None:
    """Background body of a discovery run. Own connection: sqlite objects are
    thread-affine and the request's connection is closed by the time this runs."""
    conn = None
    try:
        conn = db.connect()
        campaign = _campaign(conn, cid)
        client = _row(conn.execute("SELECT * FROM businesses WHERE id=?",
                                   (campaign["client_business_id"],)))
        profile = _row(conn.execute(
            "SELECT * FROM business_profiles WHERE workspace_id=? AND business_id=?"
            " ORDER BY version DESC LIMIT 1", (campaign["workspace_id"], campaign["client_business_id"])))
        service_fit = None
        if profile:
            stated = _loads(profile.get("prospect_categories"), []) or []
            if stated:
                service_fit = [{"key": str(k), "weight": 1.0, "why": "from the approved profile",
                                "source": "stated"} for k in stated]
        pipeline.run_campaign(conn, campaign, service_fit=service_fit, client=client,
                              profile=profile, budget_seconds=budget)
    except Exception as exc:  # the run row is already written; record why we stopped
        try:
            if conn:
                conn.execute(
                    "UPDATE campaign_runs SET status='error', error=?, finished_at=?"
                    " WHERE campaign_id=? AND status='running'", (f"{type(exc).__name__}: {exc}"[:800],
                                                                  db.utcnow(), cid))
                conn.execute("UPDATE campaigns SET status='error', updated_at=? WHERE id=?",
                             (db.utcnow(), cid))
                conn.commit()
        except Exception:
            pass
    finally:
        if conn:
            conn.close()
        with _LOCK:
            _RUNS.pop(cid, None)


@router.post("/campaigns/{cid}/run", status_code=202)
def run_campaign(cid: str, depth: str = Query(""), max_seconds: float = Query(0)):
    """Start a discovery run. Returns immediately; poll the run for progress."""
    conn = db.connect()
    try:
        campaign = _campaign(conn, cid)
        if depth:
            if depth not in DEPTHS:
                raise HTTPException(422, f"unknown search depth '{depth}'")
        with _LOCK:
            if cid in _RUNS:
                raise HTTPException(409, "this campaign is already running")
            running = _rows(conn.execute(
                "SELECT id, name FROM campaigns WHERE workspace_id=? AND status='running'",
                (campaign["workspace_id"],)))
            if [r for r in running if r["id"] != cid]:
                raise HTTPException(409, "another campaign in this workspace is running; "
                                         "wait for it to finish")
            if depth:
                conn.execute("UPDATE campaigns SET search_depth=?, updated_at=? WHERE id=?",
                             (depth, db.utcnow(), cid))
                conn.commit()
                campaign["search_depth"] = depth
            # Mark running here, in the request, so a poll immediately after this
            # call sees the state change instead of racing the worker's first write.
            conn.execute("UPDATE campaigns SET status='running', progress=?, updated_at=? WHERE id=?",
                         (json.dumps({"stage": "starting", "note": "run requested", "pct": 1}),
                          db.utcnow(), cid))
            conn.commit()
            budget = float(max_seconds or 0) or 480.0
            t = threading.Thread(target=_worker, args=(cid, budget), name=f"discover-{cid[:8]}",
                                 daemon=True)
            _RUNS[cid] = t
            t.start()
    finally:
        conn.close()
    return {"started": True, "campaign_id": cid,
            "poll": f"/api/discovery/campaigns/{cid}", "budget_s": budget}


@router.get("/campaigns/{cid}/runs")
def list_runs(cid: str):
    conn = db.connect()
    try:
        _campaign(conn, cid)
        runs = _rows(conn.execute(
            "SELECT * FROM campaign_runs WHERE campaign_id=? ORDER BY started_at DESC LIMIT 50", (cid,)))
    finally:
        conn.close()
    for r in runs:
        r["providers"] = _loads(r.get("providers"), {}) or {}
        r["stats"] = _loads(r.get("stats"), {}) or {}
        r["limitations"] = _loads(r.get("limitations"), []) or []
    return {"runs": runs}


@router.get("/runs/{run_id}")
def get_run(run_id: str):
    conn = db.connect()
    try:
        run = _row(conn.execute("SELECT * FROM campaign_runs WHERE id=?", (run_id,)))
    finally:
        conn.close()
    if not run:
        raise HTTPException(404, "run not found")
    run["providers"] = _loads(run.get("providers"), {}) or {}
    run["stats"] = _loads(run.get("stats"), {}) or {}
    run["limitations"] = _loads(run.get("limitations"), []) or []
    return run


# --------------------------------------------------------------------------- #
# prospects
# --------------------------------------------------------------------------- #
_PROSPECT_SELECT = """
SELECT p.id, p.campaign_id, p.business_id, p.distance_mi, p.score, p.classification, p.confidence,
       p.breakdown, p.signal_count, p.status, p.notes, p.client_lead_id, p.created_at, p.updated_at,
       b.name, b.category, b.category_group, b.city, b.state, b.postal_code, b.address1,
       b.phone, b.website, b.domain, b.latitude, b.longitude, b.rating, b.review_count,
       b.employee_estimate, b.years_in_business, b.is_franchise, b.source, b.source_ref,
       b.fetched_at, b.license_note,
       (SELECT full_name FROM contacts c WHERE c.business_id=b.id
         ORDER BY c.is_primary DESC, c.created_at LIMIT 1) AS contact_name,
       (SELECT email FROM contacts c WHERE c.business_id=b.id AND c.email IS NOT NULL
         ORDER BY c.is_primary DESC, c.created_at LIMIT 1) AS email
FROM campaign_prospects p JOIN businesses b ON b.id=p.business_id
"""


@router.get("/prospects")
def list_prospects(campaign_id: str = "", status: str = "", q: str = "",
                   min_score: int = Query(-1), classification: str = "",
                   category: str = "", order: str = "score", limit: int = Query(200, le=1000),
                   offset: int = 0):
    where, args = [], []
    if campaign_id:
        where.append("p.campaign_id=?")
        args.append(campaign_id)
    if status:
        where.append("p.status=?")
        args.append(status)
    if classification:
        where.append("p.classification=?")
        args.append(classification)
    if category:
        where.append("b.category=?")
        args.append(category)
    if min_score >= 0:
        where.append("p.score>=?")
        args.append(min_score)
    if q:
        where.append("(b.name LIKE ? OR b.domain LIKE ? OR b.city LIKE ?)")
        args.extend([f"%{q}%"] * 3)
    order_sql = {"score": "p.score DESC, b.name", "name": "b.name", "distance": "p.distance_mi",
                 "newest": "p.created_at DESC", "signals": "p.signal_count DESC, p.score DESC"
                 }.get(order, "p.score DESC, b.name")
    sql = _PROSPECT_SELECT
    if where:
        sql += " WHERE " + " AND ".join(where)
    conn = db.connect()
    try:
        total = _row(conn.execute(
            "SELECT COUNT(*) AS n FROM campaign_prospects p JOIN businesses b ON b.id=p.business_id"
            + (" WHERE " + " AND ".join(where) if where else ""), tuple(args)))
        rows = _rows(conn.execute(sql + f" ORDER BY {order_sql} LIMIT ? OFFSET ?",
                                  (*args, limit, offset)))
    finally:
        conn.close()
    for r in rows:
        r["breakdown"] = _loads(r.get("breakdown"), {}) or {}
    return {"total": (total or {}).get("n", 0), "prospects": rows}


# Declared before /prospects/{pid}: first match wins, so a late literal path is
# swallowed by the dynamic one and the download 404s as "no such prospect".
@router.get("/prospects/export.csv")
def export_prospects(campaign_id: str = "", min_score: int = Query(0)):
    """CSV of the campaign's prospects, evidence included.

    Every claim travels with the URL that supports it, so the file is still
    honest once it leaves this app.
    """
    conn = db.connect()
    try:
        rows = _rows(conn.execute(
            _PROSPECT_SELECT + " WHERE p.campaign_id=? AND p.score>=?"
            " ORDER BY p.score DESC", (campaign_id, min_score))) if campaign_id else []
        for r in rows:
            r["signals"] = _rows(conn.execute(
                "SELECT kind, evidence, source_url, origin FROM lead_signals WHERE business_id=?"
                " ORDER BY weight DESC LIMIT 3", (r["business_id"],)))
    finally:
        conn.close()
    buf = io.StringIO()
    cols = ["name", "category", "city", "state", "postal_code", "address1", "phone", "website",
            "domain", "email", "score", "classification", "confidence", "distance_mi",
            "signal_count", "status", "rating", "review_count", "employee_estimate",
            "source", "source_url", "last_verified", "top_evidence", "evidence_url",
            "score_reasons"]
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        sig = (r.get("signals") or [{}])[0]
        breakdown = _loads(r.get("breakdown"), {}) or {}
        reasons = "; ".join(v.get("reason", "") for v in breakdown.values() if isinstance(v, dict))
        w.writerow({**r, "source_url": r.get("source_ref") or "",
                    "last_verified": r.get("fetched_at") or "",
                    "top_evidence": sig.get("evidence", ""),
                    "evidence_url": sig.get("source_url", ""),
                    "score_reasons": reasons[:900]})
    from fastapi import Response
    return Response(content=buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition":
                             f'attachment; filename="reach-prospects-{campaign_id[:8] or "all"}.csv"'})


@router.get("/prospects/{pid}/find-email")
def find_prospect_email(pid: str):
    """Look for the prospect's email on the business's own website.

    Read-only on purpose: this is the evidence-gathering stage. It fetches the
    page the business published, returns every address it found with the URL
    and the matched snippet, and writes nothing. Persisting an address (with
    `email_source='website'`, `source_url`, `verify_status='unverified'`) is a
    separate decision that belongs to the operator and to `check_send`.

    A prospect with no website, or a site that times out, returns
    `reason='not_found'` rather than an error: one dead site must not fail the
    caller, and no address is ever reconstructed from a name and a domain.
    """
    conn = db.connect()
    try:
        biz = _row(conn.execute(
            "SELECT b.name, b.website, b.domain FROM campaign_prospects p"
            " JOIN businesses b ON b.id=p.business_id WHERE p.id=?", (pid,)))
    finally:
        conn.close()
    if not biz:
        raise HTTPException(404, "prospect not found")
    website = (biz.get("website") or "").strip() or (biz.get("domain") or "").strip()
    found, report = enrich_registry.run(
        enrich_registry.EnrichContext(website=website, kinds=("email",))
    )
    result = {
        "emails": found.emails,
        "reason": found.reason,
        "site_url": found.site_url,
        "detail": found.detail,
        # Which providers actually ran, and which were off. Without this an
        # empty `emails` list cannot be told apart from a provider that was
        # never asked.
        "providers": report["providers"],
        "skipped": report["skipped"],
    }
    result["business"] = biz.get("name") or ""
    return result


@router.get("/prospects/{pid}")
def get_prospect(pid: str):
    conn = db.connect()
    try:
        p = _row(conn.execute(_PROSPECT_SELECT + " WHERE p.id=?", (pid,)))
        if not p:
            raise HTTPException(404, "prospect not found")
        p["breakdown"] = _loads(p.get("breakdown"), {}) or {}
        p["signals"] = _rows(conn.execute(
            "SELECT id, kind, evidence, source_url, origin, confidence, weight, observed_at"
            " FROM lead_signals WHERE business_id=? ORDER BY weight DESC, observed_at DESC",
            (p["business_id"],)))
        p["contacts"] = _rows(conn.execute(
            "SELECT id, full_name AS name, title, email, email_status, email_source, linkedin,"
            " is_primary, verified_at, created_at FROM contacts WHERE business_id=?"
            " ORDER BY is_primary DESC, created_at", (p["business_id"],)))
        p["campaign"] = _row(conn.execute(
            "SELECT id, name, search_depth, min_score, client_business_id FROM campaigns WHERE id=?",
            (p["campaign_id"],)))
        p["other_campaigns"] = _rows(conn.execute(
            "SELECT cp.campaign_id, c.name, cp.score, cp.status FROM campaign_prospects cp"
            " JOIN campaigns c ON c.id=cp.campaign_id"
            " WHERE cp.business_id=? AND cp.campaign_id<>?", (p["business_id"], p["campaign_id"])))
        p["activities"] = _rows(conn.execute(
            "SELECT id, kind, body, author, occurred_at FROM activities"
            " WHERE business_id=? ORDER BY occurred_at DESC LIMIT 40", (p["business_id"],)))
    finally:
        conn.close()
    return p


@router.patch("/prospects/{pid}")
def update_prospect(pid: str, body: ProspectPatch):
    conn = db.connect()
    try:
        p = _row(conn.execute("SELECT * FROM campaign_prospects WHERE id=?", (pid,)))
        if not p:
            raise HTTPException(404, "prospect not found")
        sets: dict[str, Any] = {}
        if body.status is not None:
            if body.status not in PROSPECT_STATUSES:
                raise HTTPException(422, f"unknown status '{body.status}'")
            sets["status"] = body.status
        if body.notes is not None:
            sets["notes"] = body.notes
        if not sets:
            return {"id": pid, "updated": 0}
        sets["updated_at"] = db.utcnow()
        conn.execute(f"UPDATE campaign_prospects SET {', '.join(f'{k}=?' for k in sets)} WHERE id=?",
                     (*sets.values(), pid))
        conn.commit()
    finally:
        conn.close()
    return {"id": pid, "updated": len(sets) - 1}


@router.post("/prospects/{pid}/promote", status_code=201)
def promote_prospect(pid: str, status: str = Query("new")):
    """Turn a discovered prospect into a client lead - the row real outreach uses."""
    if status not in CLIENT_STATUSES:
        raise HTTPException(422, f"unknown lead status '{status}'")
    conn = db.connect()
    try:
        p = _row(conn.execute(
            "SELECT p.*, c.client_business_id, c.workspace_id FROM campaign_prospects p"
            " JOIN campaigns c ON c.id=p.campaign_id WHERE p.id=?", (pid,)))
        if not p:
            raise HTTPException(404, "prospect not found")
        now = db.utcnow()
        existing = _row(conn.execute(
            "SELECT id FROM client_leads WHERE client_business_id=? AND business_id=?",
            (p["client_business_id"], p["business_id"])))
        if existing:
            conn.execute("UPDATE campaign_prospects SET status='promoted', client_lead_id=?, updated_at=?"
                         " WHERE id=?", (existing["id"], now, pid))
            conn.commit()
            return {"lead_id": existing["id"], "created": False}
        lead_id = db.new_id()
        conn.execute(
            "INSERT INTO client_leads (id, workspace_id, client_business_id, business_id, fit, status,"
            " origin, assigned_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (lead_id, p["workspace_id"], p["client_business_id"], p["business_id"], p["score"],
             status, "research", "discovery", now, now))
        conn.execute("UPDATE campaign_prospects SET status='promoted', client_lead_id=?, updated_at=?"
                     " WHERE id=?", (lead_id, now, pid))
        conn.commit()
    finally:
        conn.close()
    return {"lead_id": lead_id, "created": True}


# --------------------------------------------------------------------------- #
# intelligence that is not per-campaign
# --------------------------------------------------------------------------- #
@router.get("/signals/{business_id}")
def business_signals(business_id: str):
    conn = db.connect()
    try:
        rows = _rows(conn.execute(
            "SELECT id, kind, evidence, source_url, origin, confidence, weight, observed_at"
            " FROM lead_signals WHERE business_id=? ORDER BY weight DESC", (business_id,)))
    finally:
        conn.close()
    return {"business_id": business_id, "signals": rows}


@router.get("/stats")
def discovery_stats():
    """The dashboard numbers. Counts only - nothing here estimates."""
    conn = db.connect()
    try:
        ws = _workspace(conn)
        totals = _row(conn.execute(
            "SELECT COUNT(*) AS discovered,"
            " SUM(CASE WHEN p.score>=75 THEN 1 ELSE 0 END) AS high,"
            " SUM(CASE WHEN p.score>=60 AND p.score<75 THEN 1 ELSE 0 END) AS qualified,"
            " ROUND(AVG(p.score),1) AS avg_score,"
            " SUM(CASE WHEN p.signal_count>0 THEN 1 ELSE 0 END) AS with_signals,"
            " SUM(CASE WHEN p.status='promoted' THEN 1 ELSE 0 END) AS promoted,"
            " SUM(CASE WHEN EXISTS(SELECT 1 FROM contacts ct WHERE ct.business_id=p.business_id"
            "   AND ct.phone IS NOT NULL AND TRIM(ct.phone)<>'') THEN 1 ELSE 0 END) AS has_phone"
            " FROM campaign_prospects p JOIN campaigns c ON c.id=p.campaign_id"
            " WHERE c.workspace_id=?", (ws["id"],))) or {}
        by_industry = _rows(conn.execute(
            "SELECT b.category AS key, COUNT(*) AS n, ROUND(AVG(p.score),1) AS avg_score"
            " FROM campaign_prospects p JOIN businesses b ON b.id=p.business_id"
            " JOIN campaigns c ON c.id=p.campaign_id WHERE c.workspace_id=?"
            " GROUP BY b.category ORDER BY n DESC LIMIT 12", (ws["id"],)))
        for r in by_industry:
            r["label"] = taxonomy.label(r["key"]) if r["key"] else "uncategorised"
        by_area = _rows(conn.execute(
            "SELECT b.state, b.city, COUNT(*) AS n FROM campaign_prospects p"
            " JOIN businesses b ON b.id=p.business_id JOIN campaigns c ON c.id=p.campaign_id"
            " WHERE c.workspace_id=? GROUP BY b.state, b.city ORDER BY n DESC LIMIT 12", (ws["id"],)))
        by_score = _rows(conn.execute(
            "SELECT p.classification, COUNT(*) AS n FROM campaign_prospects p"
            " JOIN campaigns c ON c.id=p.campaign_id WHERE c.workspace_id=?"
            " GROUP BY p.classification", (ws["id"],)))
        recent = _rows(conn.execute(
            "SELECT p.id, p.score, p.classification, p.created_at, b.name, b.city, b.state, c.name AS campaign"
            " FROM campaign_prospects p JOIN businesses b ON b.id=p.business_id"
            " JOIN campaigns c ON c.id=p.campaign_id WHERE c.workspace_id=?"
            " ORDER BY p.created_at DESC LIMIT 10", (ws["id"],)))
        runs = _rows(conn.execute(
            "SELECT r.id, r.status, r.started_at, r.finished_at, r.stats, r.limitations, c.name AS campaign"
            " FROM campaign_runs r JOIN campaigns c ON c.id=r.campaign_id"
            " WHERE r.workspace_id=? ORDER BY r.started_at DESC LIMIT 8", (ws["id"],)))
    finally:
        conn.close()
    for r in runs:
        r["stats"] = _loads(r.get("stats"), {}) or {}
        r["limitations"] = _loads(r.get("limitations"), []) or []
    totals = totals or {}
    discovered = totals.get("discovered") or 0
    # Kept for the old dashboard, and deliberately the crudest possible reading:
    # share of prospects with any phone number. It is not coverage - it ignores
    # email and it cannot say whether a gap is the data's fault or a provider's -
    # so /api/discovery/enrichment/coverage is the number to show an operator.
    totals["contact_completeness"] = round(100.0 * (totals.get("has_phone") or 0) / discovered, 1) \
        if discovered else 0.0
    return {"totals": totals, "by_industry": by_industry, "by_area": by_area,
            "by_score": by_score, "recent": recent, "runs": runs,
            "providers": sources_registry.describe()}
