# REACH — market intelligence upgrade

Date: 2026-12-01
Status: in progress
Scope: extend the deployed app at https://reach.cyberalsolutions.com. Nothing is
rewritten; every existing table, route and UI view stays where it is.

## What already exists (survey, 2026-12-01)

* FastAPI + SQLite, single-page vanilla dashboard at `app/static/index.html`.
* `businesses` is a pure company registry; `workspace_clients` says who our
  clients are; `client_leads` says which client a prospect is a lead for.
* `app/research.py` already crawls a site (home/about/services/pricing/contact,
  plus tagged deep pages), keeps provenance and refuses to invent a domain.
* `app/audit.py` produces deterministic, evidence-bearing site findings.
* `app/discover.py` extracts public email/phone from a prospect's own site.
* `app/verify.py` runs DNS/MX/SPF checks; `app/compliance.py` owns suppression.
* `research_queue` + `app/worker.py` + the WSL Hermes worker already run one
  agent turn per queued item and write the result back over HTTP.
* `app/scoring.py` scores a business against a client's ICP (single number).

Missing for the assignment: a structured, editable business profile; a real
geographic reach engine; multi-provider prospect discovery; evidence-backed
opportunity signals; explainable 0-100 scoring with the six weighted
components; sales-intelligence assets; campaigns with progress, refresh and
exclusions; a CRM pipeline with notes/timeline/tasks; tenant usage metering.

## Design decisions

1. **Extend, do not fork.** New tables only (`business_profiles`, `campaigns`,
   `campaign_runs`, `campaign_prospects`, `lead_signals`, `activities`,
   `geo_cache`, `usage_events`); existing behaviour untouched.
2. **Every claim carries provenance.** A `lead_signals` row cannot exist without
   `source_url` + `evidence` (a verbatim quote or an audit finding code) and an
   `origin` of `fact | indicator | assessment`. Scoring reads only those rows.
3. **Providers behind one interface.** `app/sources/` with `osm` (free,
   ODbL, always available) and `places` (Google, used only when
   `GOOGLE_PLACES_API_KEY` is set). `available()` reports why a provider is off
   so the UI can say "unavailable" instead of faking results.
4. **Never silently change the ask.** `resolve_scope()` returns
   `limitations[]`; the run stores them and the UI renders them. A 250-mile
   request that only covered 40 miles says so.
5. **Scoring is arithmetic, not vibes.** Six components with fixed maxima
   (30/20/15/15/15/5), each with a reason string, and neutral credit capped at
   half for unknown data so an empty record cannot score 90.
6. **No fabricated intel.** Sales copy is composed from stored fields only. A
   missing decision-maker produces "no named contact on file — ask for the
   owner", never a guessed name. Every generated asset is labelled draft.

## Work items

- [x] schema: 8 tables + additive columns on `client_leads`, `research_queue`
- [x] `app/taxonomy.py` — 40+ prospect categories with OSM tags, Places types,
      keyword inference, and service→prospect-category reasoning
- [x] `app/geo.py` — radii, geocoding (Census → Nominatim, cached), scope
      resolution, haversine, polygon containment, coverage limits
- [x] `app/sources/{base,osm,places}.py` — provider abstraction + 2 providers
- [x] `app/scoring.py` — `score_prospect()` 0-100, six components, explainable
- [x] `app/signals.py` — evidence-backed opportunity detection (site gaps,
      hiring, multi-location, expansion, review volume)
- [x] `app/profile.py` — build/approve/edit the structured business profile
- [x] `app/discovery.py` — campaign run: scope → providers → dedupe → filter →
      score → persist, with progress + per-run stats
- [x] `app/sales_intel.py` — 6 grounded assets + talk track
- [x] `app/routes_reach.py` — profile, geo, campaigns, prospects, map, insights,
      sales intel, usage
- [x] `app/routes_crm.py` — pipeline, notes, activities, tasks, tags, export
- [x] tests: taxonomy/geo/scoring/providers/discovery/CRM
- [x] UI: Discover wizard, Campaigns, Map, AI Insights, Pipeline, Profile
- [ ] deploy + verify on prod

## Deliberate non-goals

* No billing integration (Stripe needs keys and a legal entity flow). Plans and
  usage limits are enforced server-side; the checkout button is labelled as
  not configured rather than pretending to charge.
* No LinkedIn/Google scraping. Only the website the business publishes, OSM, and
  Google Places when a key exists.
* No open-tracking pixel (house rule, and it hurts deliverability).
