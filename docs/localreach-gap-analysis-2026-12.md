# LocalReach vs. the Market — Gap Analysis
**Date:** 2026-12-09 · **Scope:** reach.cyberalsolutions.com (repo `/home/agent/workspace/localreach`) · **Basis:** code inspection + live prod probe + vendor sites read 2026-12-09

---

## 1. What we actually have (verified in code, not README)

| Layer | Reality |
|---|---|
| Discovery | OSM (keyless, default) + Google Places (opt-in). Tiled radii, `campaign_runs.limitations` records what wasn't covered. Fixed-weight score 30/20/15/15/15/5 with `breakdown`. |
| Signals | `lead_signals` rows require `evidence` + `source_url`; hiring, permits, new-business, site-audit findings. "Not performed" ≠ 0. |
| Research | Hermes worker claims `research_queue` rows, reads the domain with real tools, writes lead + draft (+ `used_llm`). |
| Sending | Mailgun, one authenticated domain (`mg.cyberalsolutions.com`), daily cap, verified-only, role-address block, suppression list, signed one-click unsubscribe, physical address. `DRY_RUN=1` default. |
| Replies | Mailgun inbound webhook → `ai.classify_reply` → `interested / question / ooo / unknown / unsubscribe / not_interested / wrong_person`; stops sequence on stop-intents; suppresses. Unknown reply is forwarded to the operator's mailbox. |
| Sequences | `sequences` + `sequence_steps`, email channel executed; `call`/`linkedin` exist as schema values with **no executor**. `sequence_steps.variant_of` column exists but **no A/B logic anywhere**. |
| UI | 6 views: overview, leads, research, sequences, outbox, voice. ~60 API routes, so lists/clients/suppressions/workspaces/ai-profiles/campaigns scope-editing are **API-only**. No inbox screen — replies are read in webmail. |
| Identity | One shared bearer token. `users` table (owner/manager/member) exists but **no login, no roles enforced, no multi-tenant separation at the UI**. |

**Differentiators worth protecting:** evidence-or-nothing signals, explainable scoring, a compliance gate that refuses with a *named reason*, the site-audit lead magnet, self-hosted / no per-seat pricing, coverage limitations reported instead of silently shrunk, open API.

---

## 2. How the market solves it

### A. Resquared (the product we cloned) — now four pillars, not one
From re2.ai (read 2026-12-09):

1. **Database** — 14,781,309 US/CA businesses, "verified emails and phones", owner/staff names on premium. This is the moat.
2. **Prospecting** — per-message AI handwriting referencing hours/neighborhood/reviews; **built-in industry playbooks** ("sequences that already convert"); social messaging as well as email.
3. **AI Learning** — model improves from every campaign's reply data; custom AI training on higher tiers.
4. **Analytics** — open/reply rate **by industry and region**, **industry benchmarks**, **A/B testing built in with automatic winners**, **weekly Monday digest**.
5. **Infrastructure** — **pre-warmed shared sending domains, rotation, continuous inbox-placement monitoring (they publish 98.4% inbox / sender score 96), zero DNS work.**
- Pipeline management (light CRM), HubSpot native sync (Salesforce via BCC), reporting. **No SMS.**
- Pricing ~$550–600/mo; dedicated CSM, SSO, 4,500 emails/mo on the top tier; free self-serve "Find your buyers" tool as the top of a PLG funnel.

### B. Outbound engines — Instantly, Smartlead
Instantly: unlimited sending accounts, built-in warmup, **Unibox** unified inbox with AI reply labels, LinkedIn/webhook steps, 450M+ lead DB with **waterfall enrichment across 5+ providers**, 13 filters incl. lookalikes, job-posting/news/funding enrichment, website-visitor identification, CRM export, 10+ AI agents, from $47/mo.
Smartlead: **SmartInfra** (dedicated IPs/tenants), **SmartDelivery** placement data, **Ultra Premium Warmup**, SmartProspect verification, **Master Inbox**, **SmartDialer** (AI multichannel calls), mobile app, white-label, API, 100k+ businesses.

### C. Agency platform — GoHighLevel
$97/$297/$497 per month, **unlimited sub-accounts and users**, white-label desktop + mobile app, CRM/pipelines, 2-way SMS + email, inbound/outbound calling, **booking calendars**, **reputation management / review requests**, GBP-adjacent local tooling, reporting dashboards, workflow automation, SaaS mode for resale. This is the "everything a local-business agency needs" bundle we are not.

### D. AI-SDR wave (11x / Artisan / AiSDR / Instantly AI SDR)
Bar is now: autonomous prospecting + research, multichannel touch, reply handling with intent + auto-booking, meeting handoff to a human, weekly performance narrative. We already have the research half; we lack the handoff half.

---

## 3. Gap matrix

| Capability | LocalReach | Resquared | Instantly/Smartlead | GHL | Verdict |
|---|---|---|---|---|---|
| Verified contact data at scale | ✗ OSM = names/phones, few emails | 14.7M verified | 450M + waterfall | ✗ | **#1 gap** |
| Sending domain pool + warmup + rotation | ✗ one domain | ✓ managed | ✓ | partial | **#2 gap** |
| Inbox placement / sender-score monitoring | ✗ | ✓ | ✓ | ✗ | #2 |
| Unified reply inbox (read/reply in-app) | ✗ webmail only | ✓ | ✓ Unibox/Master Inbox | ✓ | **#3 gap** |
| Reply intent classification | ✓ (better than most) | ✓ | ✓ | ✓ | keep |
| Booking link / meeting handoff | ✗ | partial | partial | ✓ | #3 |
| A/B testing | schema only | ✓ auto-winner | ✓ | ✓ | **#4 gap** |
| Industry benchmarks + weekly digest | ✗ | ✓ | partial | ✓ | #4 |
| Built-in vertical playbooks | ✗ (taxonomy only) | ✓ | ✓ templates | ✓ | #4 |
| CRM sync | ✗ | ✓ HubSpot | ✓ | ✓ own | #5 |
| Multi-user / roles / SSO / client logins | ✗ (token; unused `users`) | ✓ | ✓ teams | ✓ | **#6 gap (blocker to reselling)** |
| SMS / dialer / LinkedIn / IG DM | ✗ (schema only) | social + no SMS | ✓ | ✓ | later |
| Mobile app | ✗ (SPA, no PWA manifest) | ✓ | ✓ | ✓ | later |
| Reputation/reviews, GBP, local SEO | ✗ | ✗ | ✗ | ✓ | out of scope |
| Signal-triggered outreach w/ evidence | ✓ | ✗ marketed | partial (job/news) | ✗ | **moat** |
| Compliance gate w/ named refusal reasons | ✓ strong | unknown | partial | partial | **moat** |
| Explainable scoring | ✓ | opaque "Re2 Score" | ✗ | ✗ | **moat** |
| Site-audit lead magnet | ✓ | ✗ | ✗ | ✗ | **moat** |
| Self-serve free tool → signup funnel | ✗ | ✓ | ✓ | partial | growth |
| Client-facing branded reporting | ✗ | ✓ | ✓ | ✓ | #6 |

---

## 4. The uncomfortable headline

**Our AI is not the weak part. The funnel can't fill itself.**

Discovery produces businesses, but sending requires a *verified email* (`check_send` refuses `no_contact`). OSM rarely has one. So every campaign depends on a human or the research worker finding an address one business at a time — that is the throughput ceiling, and it is exactly the thing Resquared sells as its 14.7M-contact moat.

Second: we send from a **single** Mailgun domain with no rotation or placement monitoring. Resquared advertises 98.4% inbox placement as a product; we have no number at all, and one bad campaign damages the domain that also carries Cyberal's client transactional mail if `mg.` is shared.

---

## 5. Recommended build order

**Wave 1 — make the machine able to run (2–3 weeks)**
1. **Contact enrichment step** in discovery: for each prospect without an email, run a waterfall (site crawl for published addresses → Hunter/Apollo-style API → licensed local data). Respect the licensing rule: no Google/Foursquare copying; store provenance + `source_url` per contact like we do for signals. Adds `contacts.source`, `confidence`.
2. **Sending pool**: 3–4 dedicated subdomains, per-domain daily caps, round-robin in `mailer`, warmup ramp schedule, and a `deliverability_daily` table (bounce %, complaint %, placement test result). Refuse to send if bounce > 3% or complaint > 0.1%.
3. **Inbox view (7th UI tab)**: list `messages` where direction=inbound, thread by contact, show intent label, one-click reply (still res.send via Mailgun so the thread stays coherent), and "book meeting" that inserts a booking link.

**Wave 2 — make it convert (2–3 weeks)**
4. Reply → **booking link** (Cal.com self-hosted or Calendly) injected into step 1 and into the reply composer; set pipeline stage to `meeting` on click (webhook).
5. **A/B**: execute `variant_of` — split enrollments 50/50, track reply rate per variant, auto-promote winner after N sends, surface in sequences UI. Schema already has the column.
6. **Weekly digest** (we already run cron): Sun 08:00 email to Ryan — sent, replies, reply rate by campaign, best subject, suppressed count, domain health, "what to do next".

**Wave 3 — make it a product (3–4 weeks)**
7. **Real auth**: wire the existing `users` table — workspace-scoped login, owner/manager/member enforcement, invite flow. Without this the thing cannot be handed to a Cyberal client.
8. **Branded client report** (PDF/portal link): campaign performance + leads delivered, white-labeled — this is what justifies a yearly fee.
9. **Vertical playbooks**: 5 sequences for Cyberal's real buyers (excavation/contractors, dental/med, restaurants, professional services, retail) with proven subject/body skeletons, not blank templates.
10. **UI parity for API-only surfaces**: lists, suppressions, campaigns scope editor, ai-profiles. Currently only reachable by curl.

**Deliberately not building:** own 14M database (licensing + cost; rent data instead), open tracking (product decision), SMS/dialer (GHL territory), review management (different product).

---

## 6. Sources
- re2.ai — `/`, `/pricing`, `/platform/{analytics,prospecting,infrastructure}`, `/answers/what-is-resquared` (read 2026-12-09)
- instantly.ai — `/features`, `/pricing`
- smartlead.ai — `/`
- gohighlevel.com — `/pricing`
- LocalReach repo: `app/compliance.py`, `app/verify.py`, `app/routes_webhooks.py`, `app/routes_campaigns.py`, `db/schema.sql`, `app/static/index.html`
