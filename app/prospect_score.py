"""Prospect scoring - 0-100, with every point traceable to a reason.

The weights are fixed by product spec so two prospects are always comparable:

    service alignment   30
    industry alignment  20
    geographic fit      15
    size / suitability  15
    buying signals      15
    data completeness    5

Three rules keep this honest:

1. **No free credit.** A missing fact scores zero and says "unknown", it does not
   score average. The one exception is size, where the neutral band exists so a
   business with no size evidence is neither punished nor rewarded - and it is
   labelled as neutral in the breakdown.
2. **Signals need evidence.** Only `lead_signals` rows (which cannot exist
   without a source URL and a verbatim quote) can move the signal component.
3. **The total is the sum of the parts.** `score` is computed from `breakdown`
   and never adjusted afterwards to hit a nicer number.
"""

from __future__ import annotations

from . import taxonomy

WEIGHTS = {
    "service": 30,
    "industry": 20,
    "geo": 15,
    "size": 15,
    "signals": 15,
    "completeness": 5,
}

CLASSIFICATIONS = [
    (90, "excellent", "Excellent opportunity"),
    (75, "high", "High potential"),
    (60, "qualified", "Qualified prospect"),
    (40, "possible", "Possible opportunity"),
    (0, "low", "Low priority"),
]


def classify(score: int) -> tuple[str, str]:
    for floor, key, label in CLASSIFICATIONS:
        if score >= floor:
            return key, label
    return "low", "Low priority"


def _part(points: float, maximum: int, reason: str, basis: str = "fact") -> dict:
    return {"points": int(max(0, min(maximum, round(points)))), "max": maximum,
            "reason": reason, "basis": basis}


def score_prospect(business: dict, *, campaign: dict, distance_mi: float | None,
                   signals: list[dict] | None = None, service_fit: dict | None = None,
                   has_contact: bool = False) -> dict:
    """Return {score, classification, classification_label, confidence, breakdown, explain}.

    `business` is a businesses row. `campaign` supplies services, industries and radius.
    `service_fit` is the taxonomy mapping {category_key: weight} the client profile produced;
    when it is missing we fall back to the campaign's own industry list.
    """
    signals = signals or []
    breakdown: dict[str, dict] = {}
    categories = set((campaign.get("industries") or []))
    radius = float(campaign.get("radius_mi") or 0) or None
    cat = (business.get("category") or "").strip()

    # ---- 1. service alignment (30) -------------------------------------
    fit_map = service_fit or {}
    if cat and cat in fit_map:
        w = float(fit_map[cat].get("weight", 0.5) if isinstance(fit_map[cat], dict) else fit_map[cat])
        pts = WEIGHTS["service"] * min(1.0, max(0.35, w))
        why = (fit_map[cat].get("why") if isinstance(fit_map[cat], dict) else "") or "category buys the promoted service"
        breakdown["service"] = _part(pts, WEIGHTS["service"], f"{taxonomy.label(cat)}: {why}", "assessment")
    elif cat and categories and cat in categories:
        breakdown["service"] = _part(WEIGHTS["service"] * 0.6, WEIGHTS["service"],
                                     "selected as a target industry for this campaign", "fact")
    else:
        breakdown["service"] = _part(0, WEIGHTS["service"],
                                     f"{taxonomy.label(cat) if cat else 'unknown category'} is not a category this offer targets",
                                     "fact")

    # ---- 2. industry alignment (20) ------------------------------------
    group = business.get("category_group") or taxonomy.group_of(cat)
    industry_hits = [c for c in categories if c == cat]
    group_hits = [c for c in categories if taxonomy.group_of(c) == group and c != cat]
    if industry_hits:
        breakdown["industry"] = _part(WEIGHTS["industry"], WEIGHTS["industry"],
                                      f"exact target industry: {taxonomy.label(cat)}", "fact")
    elif group_hits:
        breakdown["industry"] = _part(WEIGHTS["industry"] * 0.7, WEIGHTS["industry"],
                                      f"same industry group ({group}) as target {taxonomy.label(group_hits[0])}", "fact")
    elif not categories:
        breakdown["industry"] = _part(WEIGHTS["industry"] * 0.5, WEIGHTS["industry"],
                                      "campaign targets all industries, so no industry filter applies", "assessment")
    else:
        breakdown["industry"] = _part(0, WEIGHTS["industry"],
                                      f"outside the selected industries ({', '.join(taxonomy.label(c) for c in categories[:3])})",
                                      "fact")

    # ---- 3. geographic fit (15) ----------------------------------------
    if distance_mi is None:
        breakdown["geo"] = _part(0, WEIGHTS["geo"], "no coordinates, so distance is unverified", "unknown")
    elif not radius:
        breakdown["geo"] = _part(WEIGHTS["geo"], WEIGHTS["geo"], "campaign has no radius limit", "fact")
    elif distance_mi <= radius * 0.5:
        breakdown["geo"] = _part(WEIGHTS["geo"], WEIGHTS["geo"],
                                 f"{distance_mi:.1f} mi from the search centre, well inside the {radius:.0f}-mile area", "fact")
    elif distance_mi <= radius:
        frac = 1 - 0.45 * ((distance_mi - radius * 0.5) / (radius * 0.5))
        breakdown["geo"] = _part(WEIGHTS["geo"] * frac, WEIGHTS["geo"],
                                 f"{distance_mi:.1f} mi from the search centre, inside the {radius:.0f}-mile area", "fact")
    else:
        breakdown["geo"] = _part(0, WEIGHTS["geo"],
                                 f"{distance_mi:.1f} mi away, outside the {radius:.0f}-mile area", "fact")

    # ---- 4. size / suitability (15) ------------------------------------
    reviews = int(business.get("review_count") or 0)
    employees = business.get("employee_estimate")
    locations = business.get("location_count") or business.get("num_locations")
    if reviews or employees:
        if reviews >= 100 or (employees or 0) >= 50:
            pts, band = WEIGHTS["size"], "established and busy"
        elif reviews >= 50 or (employees or 0) >= 20:
            pts, band = WEIGHTS["size"] * 0.8, "solid mid-size presence"
        elif reviews >= 20:
            pts, band = WEIGHTS["size"] * 0.6, "established small business"
        elif reviews >= 5:
            pts, band = WEIGHTS["size"] * 0.4, "small but active"
        else:
            pts, band = WEIGHTS["size"] * 0.2, "little public activity"
        basis_bits = []
        if reviews:
            basis_bits.append(f"{reviews} public reviews")
        if employees:
            basis_bits.append(f"~{employees} employees")
        if locations and int(locations) > 1:
            pts += WEIGHTS["size"] * 0.1
            basis_bits.append(f"{locations} locations")
        breakdown["size"] = _part(pts, WEIGHTS["size"], f"{band} ({', '.join(basis_bits)})", "fact")
    else:
        breakdown["size"] = _part(WEIGHTS["size"] * 0.4, WEIGHTS["size"],
                                  "no size evidence available - neutral credit, not a judgement", "unknown")

    # ---- 5. buying signals (15) ----------------------------------------
    usable = [s for s in signals if (s.get("source_url") or "").strip() and (s.get("evidence") or "").strip()]
    weight_sum = sum(float(s.get("weight") or 1.0) for s in usable)
    if usable:
        pts = min(WEIGHTS["signals"], weight_sum * 3.0)
        kinds = sorted({s.get("kind") or "signal" for s in usable})
        breakdown["signals"] = _part(pts, WEIGHTS["signals"],
                                     f"{len(usable)} evidence-backed signal(s): {', '.join(kinds)}", "fact")
    else:
        breakdown["signals"] = _part(0, WEIGHTS["signals"],
                                     "no buying signal observed - absence of evidence, not evidence of no need", "unknown")

    # ---- 6. data completeness (5) --------------------------------------
    checks = {
        "phone": bool((business.get("phone") or "").strip()),
        "website": bool((business.get("website") or business.get("domain") or "").strip()),
        "street address": bool((business.get("address1") or "").strip()),
        "city": bool((business.get("city") or "").strip()),
        "direct contact": bool(has_contact),
    }
    have = [k for k, v in checks.items() if v]
    breakdown["completeness"] = _part(WEIGHTS["completeness"] * len(have) / len(checks), WEIGHTS["completeness"],
                                      f"has {', '.join(have) if have else 'no contact fields'}", "fact")

    total = int(sum(part["points"] for part in breakdown.values()))
    total = max(0, min(100, total))
    key, label = classify(total)

    verified = sum(1 for p in breakdown.values() if p["basis"] == "fact")
    if verified >= 5 and usable:
        confidence = "high"
    elif verified >= 3:
        confidence = "medium"
    else:
        confidence = "low"

    explain = [f"{name}: {part['points']}/{part['max']} - {part['reason']}" for name, part in breakdown.items()]
    return {
        "score": total,
        "classification": key,
        "classification_label": label,
        "confidence": confidence,
        "breakdown": breakdown,
        "explain": explain,
    }
