"""Prospect taxonomy: what kinds of businesses exist, how to find each one, and
which kinds need a given service.

The assignment's hard rule is "do not hardcode MSP-specific prospect categories".
So nothing here knows about IT. It knows about *categories of business* and about
*mappings from an observed service to the categories that buy it* - and the
mapping is keyed off the client's own extracted service list, not off who we
happen to be selling to this week.

Three consumers:
  sources/osm.py      -> `osm_tags(keys)`  builds Overpass tag filters
  sources/places.py   -> `places_types(keys)` builds Table A type filters
  discovery/scoring   -> `categories_for_services()` + `infer_from_text()`
"""

from __future__ import annotations

import re
from typing import Iterable

# key: {
#   label, group,
#   osm:    [(tag, value)]      exact Overpass matches
#   places: [type]              Google Places Table A types (subset is valid)
#   kw:     [str]               phrases that identify this category in text
# }
CATEGORIES: dict[str, dict] = {
    # --- Healthcare -------------------------------------------------------
    "medical_clinic": dict(label="Medical / primary care clinic", group="Healthcare",
        osm=[("amenity", "doctors"), ("amenity", "clinic"), ("healthcare", "doctor"), ("healthcare", "clinic")],
        places=["doctor"], kw=["medical", "clinic", "physician", "family practice", "primary care", "urgent care", "internal medicine"]),
    "dental": dict(label="Dental practice", group="Healthcare",
        osm=[("amenity", "dentist"), ("healthcare", "dentist")],
        places=["dentist"], kw=["dental", "dentist", "orthodont"]),
    "chiropractic": dict(label="Chiropractic practice", group="Healthcare",
        osm=[("healthcare", "chiropractor")],
        places=["chiropractor"], kw=["chiropractor", "chiropractic"]),
    "physical_therapy": dict(label="Physical therapy clinic", group="Healthcare",
        osm=[("healthcare", "physiotherapist")],
        places=["physiotherapist"], kw=["physical therapy", "physiotherapy", "rehab"]),
    "veterinary": dict(label="Veterinary clinic", group="Healthcare",
        osm=[("amenity", "veterinary")],
        places=["veterinary_care"], kw=["veterinary", "veterinarian", "animal hospital"]),
    "pharmacy": dict(label="Pharmacy", group="Healthcare",
        osm=[("amenity", "pharmacy")],
        places=["pharmacy"], kw=["pharmacy", "prescription"]),
    "nursing_home": dict(label="Nursing / assisted living", group="Healthcare",
        osm=[("amenity", "nursing_home"), ("social_facility", "nursing_home")],
        places=["nursing_home"], kw=["nursing home", "assisted living", "senior living", "memory care"]),
    "behavioral_health": dict(label="Behavioral / mental health practice", group="Healthcare",
        osm=[("healthcare", "psychotherapist")],
        places=["doctor"], kw=["counseling", "therapy", "behavioral health", "psychiatr"]),
    # --- Legal & professional --------------------------------------------
    "law_firm": dict(label="Law firm", group="Legal & professional",
        osm=[("office", "lawyer")],
        places=["lawyer"], kw=["attorney", "law firm", "legal services", "law office"]),
    "accounting": dict(label="Accounting / bookkeeping firm", group="Legal & professional",
        osm=[("office", "accountant")],
        places=["accounting"], kw=["cpa", "accounting", "bookkeeping", "tax preparation", "tax services"]),
    "insurance": dict(label="Insurance agency", group="Legal & professional",
        osm=[("office", "insurance")],
        places=["insurance_agency"], kw=["insurance agency", "independent agent", "insurance broker"]),
    "financial_advisor": dict(label="Financial advisor / wealth management", group="Legal & professional",
        osm=[("office", "financial"), ("office", "financial_advisor")],
        places=[], kw=["financial advisor", "wealth management", "financial planning", "investment advisor"]),
    "real_estate": dict(label="Real estate brokerage", group="Legal & professional",
        osm=[("office", "estate_agent")],
        places=["real_estate_agency"], kw=["real estate", "realtor", "property listings"]),
    "property_management": dict(label="Property management", group="Legal & professional",
        osm=[("office", "property_management")],
        places=["real_estate_agency"], kw=["property management", "rental management", "apartment management"]),
    "architecture": dict(label="Architecture firm", group="Legal & professional",
        osm=[("office", "architect")], places=[], kw=["architect"]),
    "engineering": dict(label="Engineering firm", group="Legal & professional",
        osm=[("office", "engineer")], places=[], kw=["engineering firm", "civil engineering", "structural engineering"]),
    "marketing_agency": dict(label="Marketing / advertising agency", group="Legal & professional",
        osm=[("office", "advertising_agency")],
        places=[], kw=["marketing agency", "advertising agency", "digital marketing", "seo agency"]),
    "it_services": dict(label="IT services / MSP", group="Legal & professional",
        osm=[("office", "it")],
        places=[], kw=["managed it", "msp", "it support", "it services", "cybersecurity", "network management"]),
    "consulting": dict(label="Business consulting", group="Legal & professional",
        osm=[("office", "consulting")],
        places=[], kw=["consulting", "consultant", "advisory services"]),
    "staffing": dict(label="Staffing / recruiting", group="Legal & professional",
        osm=[("office", "employment_agency")],
        places=["moving_company"], kw=["staffing", "recruiting", "employment agency", "talent"]),
    "software": dict(label="Software / SaaS company", group="Technology",
        osm=[("office", "software"), ("office", "company")],
        places=[], kw=["software company", "saas", "software development", "app development"]),
    # --- Industrial, trades, logistics -----------------------------------
    "manufacturing": dict(label="Manufacturer", group="Industrial",
        osm=[("man_made", "works"), ("building", "industrial"), ("landuse", "industrial")],
        places=[], kw=["manufacturing", "fabrication", "machine shop", "plant", "factory", "assembly"]),
    "warehouse_logistics": dict(label="Warehouse / logistics", group="Industrial",
        osm=[("office", "logistics"), ("building", "warehouse"), ("landuse", "industrial")],
        places=[], kw=["logistics", "distribution", "warehouse", "freight", "trucking", "3pl"]),
    "construction": dict(label="Construction / general contractor", group="Trades & construction",
        osm=[("craft", "builder"), ("office", "construction_company")],
        places=[], kw=["general contractor", "construction", "builders", "remodeling", "build out"]),
    "hvac": dict(label="HVAC contractor", group="Trades & construction",
        osm=[("craft", "hvac")],
        places=[], kw=["hvac", "heating and cooling", "furnace", "air conditioning"]),
    "plumbing": dict(label="Plumbing contractor", group="Trades & construction",
        osm=[("craft", "plumber")],
        places=["plumber"], kw=["plumbing", "plumber", "drain cleaning"]),
    "electrical": dict(label="Electrical contractor", group="Trades & construction",
        osm=[("craft", "electrician")],
        places=["electrician"], kw=["electrical contractor", "electrician", "electric service"]),
    "roofing": dict(label="Roofing contractor", group="Trades & construction",
        osm=[("craft", "roofer")],
        places=["roofing_contractor"], kw=["roofing", "roofer", "roof replacement"]),
    "landscaping": dict(label="Landscaping / lawn care", group="Trades & construction",
        osm=[("craft", "gardener"), ("landuse", "grass"), ("shop", "garden_centre")],
        places=[], kw=["landscaping", "lawn care", "tree service", "grounds maintenance"]),
    "cleaning": dict(label="Commercial cleaning", group="Trades & construction",
        osm=[("craft", "cleaning")],
        places=["laundry"], kw=["commercial cleaning", "janitorial", "office cleaning", "custodial"]),
    "auto_repair": dict(label="Auto repair shop", group="Automotive",
        osm=[("shop", "car_repair"), ("craft", "car_repair")],
        places=["car_repair"], kw=["auto repair", "mechanic", "service center", "collision"]),
    "car_dealer": dict(label="Car dealership", group="Automotive",
        osm=[("shop", "car")],
        places=["car_dealer"], kw=["dealership", "auto sales", "car lot"]),
    # --- Food, retail, hospitality ---------------------------------------
    "restaurant": dict(label="Restaurant / food service", group="Food & hospitality",
        osm=[("amenity", "restaurant"), ("amenity", "fast_food")],
        places=["restaurant"], kw=["restaurant", "grill", "diner", "pizzeria", "food service"]),
    "cafe_bakery": dict(label="Cafe / bakery", group="Food & hospitality",
        osm=[("amenity", "cafe"), ("shop", "bakery")],
        places=["cafe", "bakery"], kw=["cafe", "coffee shop", "bakery", "espresso"]),
    "hotel": dict(label="Hotel / lodging", group="Food & hospitality",
        osm=[("tourism", "hotel"), ("tourism", "motel"), ("tourism", "guest_house")],
        places=["hotel", "lodging"], kw=["hotel", "motel", "inn", "suites", "lodging"]),
    "retail_store": dict(label="Retail store", group="Retail",
        osm=[("shop", "department_store"), ("shop", "clothes"), ("shop", "hardware"), ("shop", "furniture"), ("shop", "electronics")],
        places=["department_store", "clothing_store", "hardware_store", "furniture_store", "electronics_store"],
        kw=["retail", "store", "boutique", "showroom"]),
    "grocery": dict(label="Grocery / convenience", group="Retail",
        osm=[("shop", "supermarket"), ("shop", "convenience")],
        places=["supermarket", "convenience_store"], kw=["grocery", "supermarket", "convenience store", "market"]),
    "salon_spa": dict(label="Salon / spa", group="Personal services",
        osm=[("shop", "beauty"), ("shop", "hairdresser"), ("leisure", "spa")],
        places=["beauty_salon", "hair_salon", "spa"], kw=["salon", "barber", "spa", "nails", "med spa"]),
    "gym": dict(label="Gym / fitness studio", group="Personal services",
        osm=[("leisure", "fitness_centre"), ("leisure", "sports_centre")],
        places=["gym"], kw=["gym", "fitness", "crossfit", "martial arts", "pilates"]),
    "funeral_home": dict(label="Funeral home", group="Personal services",
        osm=[("shop", "funeral_directors"), ("amenity", "funeral_hall")],
        places=["funeral_home"], kw=["funeral home", "mortuary", "cremation"]),
    # --- Community, education, nonprofit ---------------------------------
    "church": dict(label="Church / place of worship", group="Nonprofit & community",
        osm=[("amenity", "place_of_worship")],
        places=["church"], kw=["church", "ministry", "congregation", "parish", "synagogue", "mosque"]),
    "nonprofit": dict(label="Nonprofit organization", group="Nonprofit & community",
        osm=[("office", "ngo"), ("office", "charity"), ("office", "association")],
        places=[], kw=["nonprofit", "non-profit", "charity", "foundation", "association"]),
    "school": dict(label="School / education", group="Education",
        osm=[("amenity", "school"), ("amenity", "college"), ("amenity", "university")],
        places=["school", "primary_school", "secondary_school"], kw=["school", "academy", "college", "university", "district"]),
    "daycare": dict(label="Daycare / preschool", group="Education",
        osm=[("amenity", "kindergarten"), ("amenity", "childcare")],
        places=["preschool"], kw=["daycare", "preschool", "child care", "learning center"]),
    "government": dict(label="Government / municipality", group="Public sector",
        osm=[("office", "government"), ("amenity", "townhall")],
        places=["city_hall", "local_government_office"], kw=["municipality", "township", "county office", "city of"]),
}

GROUPS = sorted({c["group"] for c in CATEGORIES.values()})


# --------------------------------------------------------------------------
# Service -> who buys it.
#
# Each entry is (regex over the client's extracted services+description, weight,
# why-it-fits line used in scoring and in the UI, prospect category keys).
# Weight 1.0 = the client's core offering; 0.75 = a secondary line.
# --------------------------------------------------------------------------
SERVICE_PROSPECTS: list[tuple[str, float, str, list[str]]] = [
    # Technology
    (r"managed it|msp\b|it support|help ?desk|network management|cybersecurity|endpoint|microsoft 365|office 365|backup and disaster|disaster recovery|firewall|voip",
     1.0, "Runs business-critical systems on site with no dedicated IT staff",
     ["medical_clinic", "dental", "law_firm", "accounting", "manufacturing", "construction",
      "church", "real_estate", "insurance", "nonprofit", "property_management", "staffing"]),
    (r"web design|website design|web development|wordpress|e-?commerce",
     0.9, "Sells on a website that has to convert, be found, and stay up",
     ["dental", "medical_clinic", "law_firm", "restaurant", "hvac", "plumbing", "roofing",
      "landscaping", "salon_spa", "gym", "auto_repair", "real_estate", "church"]),
    (r"\bseo\b|search engine optimization|digital marketing|google ads|adwords|social media marketing|content marketing|paid media",
     0.9, "Competes for local search visibility where leads are won",
     ["dental", "medical_clinic", "law_firm", "restaurant", "hvac", "plumbing", "roofing",
      "landscaping", "salon_spa", "gym", "auto_repair", "real_estate", "hotel"]),
    (r"branding|graphic design|logo|print design|signage",
     0.7, "Depends on consistent presentation across locations and channels",
     ["restaurant", "church", "construction", "retail_store", "school", "real_estate", "salon_spa"]),
    (r"software development|custom software|saas|app development|automation|integration",
     0.9, "Has operational processes that still run on paper or spreadsheets",
     ["manufacturing", "warehouse_logistics", "accounting", "construction", "medical_clinic",
      "insurance", "staffing", "property_management"]),
    # Accounting / finance
    (r"bookkeeping|accounting|payroll|tax preparation|tax planning|cfo services|quickbooks",
     1.0, "Has recurring compliance and reporting obligations with a fixed calendar",
     ["restaurant", "construction", "retail_store", "salon_spa", "auto_repair", "medical_clinic",
      "real_estate", "landscaping", "hvac", "church", "nonprofit"]),
    (r"financial planning|wealth management|retirement|401\(?k\)|investment advisory",
     0.9, "Owns a business whose owners have concentrated personal and business risk",
     ["medical_clinic", "dental", "law_firm", "real_estate", "manufacturing", "construction"]),
    (r"insurance|risk management|surety|bonding",
     0.9, "Carries liability exposure that scales with headcount and job sites",
     ["construction", "real_estate", "auto_repair", "restaurant", "property_management",
      "manufacturing", "landscaping"]),
    # Legal / people
    (r"legal services|attorney|law firm|litigation|contract review|employment law|estate planning",
     1.0, "Faces contracts, employment exposure and compliance it cannot absorb alone",
     ["construction", "real_estate", "manufacturing", "medical_clinic", "restaurant",
      "property_management", "staffing"]),
    (r"staffing|recruiting|recruitment|talent acquisition|temp staffing|pEO\b|hr services",
     1.0, "Hires continuously and loses money to unfilled roles",
     ["manufacturing", "warehouse_logistics", "medical_clinic", "restaurant", "hotel",
      "accounting", "construction", "nursing_home"]),
    (r"health insurance|benefits|employee benefits",
     0.8, "Renews benefits annually and needs broker support at open enrollment",
     ["manufacturing", "construction", "medical_clinic", "accounting", "law_firm", "restaurant"]),
    # Facilities / trades
    (r"commercial cleaning|janitorial|office cleaning|custodial|floor care",
     1.0, "Maintains premises that customers and inspectors walk into",
     ["medical_clinic", "dental", "law_firm", "school", "church", "gym", "restaurant",
      "consulting", "property_management", "daycare"]),
    (r"landscaping|lawn care|grounds maintenance|tree service|snow removal",
     1.0, "Owns grounds that have to stay presentable year-round",
     ["property_management", "medical_clinic", "church", "school", "hotel", "real_estate",
      "manufacturing", "consulting"]),
    (r"hvac|heating|cooling|refrigeration|mechanical service",
     1.0, "Runs HVAC that fails expensively and needs a service contract",
     ["property_management", "real_estate", "restaurant", "hotel", "church", "school",
      "medical_clinic", "manufacturing", "retail_store", "nursing_home"]),
    (r"plumbing|drain|sewer|water heater",
     1.0, "Has plumbing that fails without warning and stops operations",
     ["property_management", "restaurant", "hotel", "medical_clinic", "school",
      "retail_store", "nursing_home", "gym"]),
    (r"electrical|electrician|generator|panel upgrade|lighting",
     1.0, "Needs licensed electrical work for expansions, backups and code compliance",
     ["property_management", "manufacturing", "restaurant", "hotel", "construction",
      "school", "medical_clinic", "warehouse_logistics"]),
    (r"roofing|roof replacement|commercial roofing|siding",
     1.0, "Owns roofs that age out on a predictable schedule across a portfolio",
     ["property_management", "real_estate", "manufacturing", "hotel", "school",
      "church", "warehouse_logistics", "retail_store"]),
    (r"general contractor|construction|remodel|build ?out|tenant improvement|concrete|framing",
     1.0, "Commissioned builds and renovations on a schedule with penalties attached",
     ["property_management", "real_estate", "hotel", "restaurant", "retail_store",
      "medical_clinic", "school", "church", "manufacturing"]),
    (r"solar|energy efficiency|led retrofit|energy audit",
     0.8, "Carries large, predictable utility spend that a capital project can cut",
     ["property_management", "manufacturing", "warehouse_logistics", "hotel",
      "school", "retail_store", "grocery"]),
    (r"security system|alarm|surveillance|camera|access control|locksmith",
     1.0, "Holds cash, prescriptions or inventory on premises after hours",
     ["retail_store", "pharmacy", "medical_clinic", "school", "church",
      "warehouse_logistics", "grocery", "funeral_home"]),
    (r"waste|junk removal|dumpster|recycling|porta",
     0.8, "Generates recurring regulated waste streams",
     ["restaurant", "construction", "property_management", "retail_store", "hotel",
      "manufacturing", "medical_clinic"]),
    (r"pest control|exterminat",
     0.9, "Fails health inspection without a documented pest programme",
     ["restaurant", "grocery", "hotel", "school", "daycare", "nursing_home",
      "medical_clinic", "warehouse_logistics"]),
    # Marketing / media
    (r"photography|videography|video production|drone",
     0.7, "Needs constant visual content to sell an experience, not a spec sheet",
     ["restaurant", "hotel", "real_estate", "church", "salon_spa", "gym", "car_dealer"]),
    (r"printing|signage|apparel|promotional products|direct mail",
     0.7, "Prints collateral, uniforms and signage on a recurring cycle",
     ["restaurant", "church", "construction", "retail_store", "school",
      "real_estate", "hvac", "gym"]),
    (r"telecom|phone system|internet|fiber|voip|structured cabling",
     1.0, "Pays for connectivity and phones that directly gate daily operations",
     ["medical_clinic", "law_firm", "real_estate", "insurance", "construction",
      "accounting", "hotel", "property_management"]),
    # Niche professional
    (r"medical billing|revenue cycle|coding services|credentialing",
     1.0, "Loses reimbursements to billing errors and payer rules it cannot track",
     ["medical_clinic", "dental", "chiropractic", "physical_therapy", "behavioral_health", "nursing_home"]),
    (r"dental (supply|equipment|lab)|dental laboratory",
     1.0, "Consumes clinical supplies and lab work on every patient",
     ["dental"]),
    (r"translation|interpret|language services",
     0.7, "Serves customers who do not speak English as a first language",
     ["medical_clinic", "law_firm", "school", "nonprofit", "government"]),
    (r"training|workforce development|safety training|osha|compliance training",
     0.9, "Must document recurring safety and compliance training for staff",
     ["manufacturing", "construction", "warehouse_logistics", "medical_clinic",
      "nursing_home", "restaurant", "school"]),
    (r"childcare|early learning|after school",
     0.8, "Serves working families and is licensed, inspected and staffed to ratio",
     ["medical_clinic", "manufacturing", "retail_store", "consulting",
      "hospital", "accounting", "government"]),
]

_CATCH_ALL = [
    ("medical_clinic", 0.6), ("dental", 0.6), ("law_firm", 0.6), ("accounting", 0.6),
    ("manufacturing", 0.55), ("construction", 0.55), ("restaurant", 0.5),
    ("retail_store", 0.5), ("real_estate", 0.55), ("nonprofit", 0.45),
    ("property_management", 0.55), ("hvac", 0.5), ("plumbing", 0.5),
]


def get(key: str) -> dict | None:
    return CATEGORIES.get((key or "").strip().lower())


def label(key: str) -> str:
    c = get(key)
    return c["label"] if c else (key or "").replace("_", " ").title()


def group_of(key: str) -> str:
    c = get(key)
    return c["group"] if c else "Other"


def keys() -> list[str]:
    return sorted(CATEGORIES)


def osm_tags(category_keys: Iterable[str]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    seen = set()
    for k in category_keys:
        c = get(k)
        for tag in (c or {}).get("osm", []):
            if tag not in seen:
                seen.add(tag)
                out.append(tag)
    return out


def places_types(category_keys: Iterable[str]) -> list[str]:
    out: list[str] = []
    for k in category_keys:
        c = get(k)
        for t in (c or {}).get("places", []):
            if t not in out:
                out.append(t)
    return out


def infer_from_text(text: str, limit: int = 3) -> list[tuple[str, int]]:
    """Rank categories by how many of their keywords appear in free text.

    Used to classify a business when a source hands us only a name or a
    description (OSM `craft=*` misses far more than it catches).
    """
    t = " " + (text or "").lower() + " "
    hits: dict[str, int] = {}
    for key, c in CATEGORIES.items():
        n = sum(1 for w in c["kw"] if w in t)
        if n:
            hits[key] = n
    ranked = sorted(hits.items(), key=lambda kv: (-kv[1], kv[0]))
    return ranked[:limit]


def classify(name: str | None, types: Iterable[str] | None = None, hint: str | None = None) -> tuple[str | None, str]:
    """Best category guess from a provider row. Returns (key, why)."""
    for t in (types or []):
        for key, c in CATEGORIES.items():
            if any(t == value for _k, value in c["osm"]) or t in c.get("places", []):
                return key, f"source tag {t}"
    ranked = infer_from_text(" ".join(filter(None, [name, hint])))
    if ranked:
        key, n = ranked[0]
        return key, f"{n} keyword match(es) in the business name"
    return None, "no category evidence"


def categories_for_services(services: Iterable[str], description: str = "",
                            stated_industries: Iterable[str] | None = None) -> list[dict]:
    """Map what a client sells onto the prospect categories that buy it.

    Returns [{key, label, weight, why, source}] ordered by weight. The caller
    stores this on the business profile so a human can delete a bad guess before
    any discovery runs - which is the whole point of an editable profile.
    """
    text = " ".join(list(services or []) + [description or ""]).lower()
    out: dict[str, dict] = {}
    for pattern, weight, why, cats in SERVICE_PROSPECTS:
        if not re.search(pattern, text):
            continue
        for key in cats:
            if key not in CATEGORIES:
                continue
            cur = out.get(key)
            if cur and cur["weight"] >= weight:
                continue
            out[key] = {"key": key, "label": label(key), "weight": round(weight, 2),
                        "why": why, "source": "service-match"}

    # A client that names its own industries always wins over our inference.
    for stated in (stated_industries or []):
        s = (stated or "").strip().lower()
        if not s:
            continue
        for key, c in CATEGORIES.items():
            if s == key or s == c["label"].lower() or s in c["kw"]:
                out[key] = {"key": key, "label": c["label"], "weight": 1.0,
                            "why": "named directly in the client's own target industries",
                            "source": "stated"}

    if not out:
        for key, w in _CATCH_ALL:
            out[key] = {"key": key, "label": label(key), "weight": w,
                        "why": "general business category; no service-specific signal in the profile yet",
                        "source": "fallback"}

    return sorted(out.values(), key=lambda d: (-d["weight"], d["label"]))
