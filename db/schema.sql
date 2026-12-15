-- LocalReach schema — portable DDL (SQLite dev / Postgres prod)
-- All ids are TEXT (uuid4 hex). Timestamps are ISO-8601 UTC TEXT.
-- Booleans are INTEGER 0/1.

PRAGMA foreign_keys = ON;

-- ============ tenancy ============
CREATE TABLE IF NOT EXISTS workspaces (
  id            TEXT PRIMARY KEY,
  name          TEXT NOT NULL,
  slug          TEXT NOT NULL UNIQUE,
  physical_address TEXT NOT NULL,      -- required in every email footer (CAN-SPAM)
  daily_send_cap   INTEGER NOT NULL DEFAULT 40,
  created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
  id            TEXT PRIMARY KEY,
  workspace_id  TEXT NOT NULL REFERENCES workspaces(id),
  email         TEXT NOT NULL,
  name          TEXT,
  role          TEXT NOT NULL DEFAULT 'member',  -- owner | manager | member
  created_at    TEXT NOT NULL,
  UNIQUE (workspace_id, email)
);

-- ============ business + contact graph ============
CREATE TABLE IF NOT EXISTS businesses (
  id            TEXT PRIMARY KEY,
  name          TEXT NOT NULL,
  category      TEXT,                  -- taxonomy leaf, e.g. 'garage_door_repair'
  category_group TEXT,
  address1      TEXT,
  city          TEXT,
  state         TEXT,
  postal_code   TEXT,
  country       TEXT DEFAULT 'US',
  latitude      REAL,
  longitude     REAL,
  phone         TEXT,
  website       TEXT,
  domain        TEXT,
  rating        REAL,
  review_count  INTEGER DEFAULT 0,
  years_in_business INTEGER,
  is_franchise  INTEGER DEFAULT 0,
  employee_estimate INTEGER,
  -- provenance is mandatory: we must be able to say where every field came from
  source        TEXT NOT NULL,         -- osm | places | yelp | manual | csv
  source_ref    TEXT,                  -- e.g. place_id, osm id
  fetched_at    TEXT,                  -- when we last refreshed provider data
  license_note  TEXT,                  -- caching/attribution constraint for this row
  -- enrichment memory (LR-05): the backfill must not crawl a site twice for the
  -- same answer, so "we looked, here is what we saw" lives on the business row.
  enrich_attempted_at TEXT,            -- last enrichment attempt, success or not
  enriched_at   TEXT,                  -- last time contact data was actually stored
  enrich_note   TEXT,                  -- what that attempt found, or why it failed
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_biz_geo ON businesses (state, city, category);
CREATE INDEX IF NOT EXISTS idx_biz_domain ON businesses (domain);

CREATE TABLE IF NOT EXISTS contacts (
  id            TEXT PRIMARY KEY,
  business_id   TEXT NOT NULL REFERENCES businesses(id),
  full_name     TEXT,
  title         TEXT,
  email         TEXT,
  email_status  TEXT DEFAULT 'unverified', -- verified | risky | invalid | unverified | guessed
  email_source  TEXT,                  -- website | hunter | apollo | manual
  verified_at   TEXT,
  -- Provenance ledger (LR-01). Every contact says how it was produced, so
  -- "found on their site / pattern-guessed / imported from a CSV" is a stored
  -- fact instead of a memory. `source` is NOT NULL with a constant default:
  -- a row written without evidence records 'unknown' rather than NULL or an
  -- invented provider name. Keep the default when adding insert paths.
  source        TEXT NOT NULL DEFAULT 'unknown', -- website | import | csv | manual | guessed | unknown
  source_url    TEXT,                  -- the page that printed the address, when there was one
  confidence    INTEGER CHECK (confidence IS NULL OR (confidence BETWEEN 0 AND 100)),
  verify_status TEXT NOT NULL DEFAULT 'unverified', -- verified | risky | invalid | unverified
  -- Phone capture (LR-03). Same rule as the address above: a call step needs
  -- a number a human can dial, so it is stored E.164 (`+17406014482`) with the
  -- method that produced it and the page that printed it. A row no extractor
  -- has looked at keeps 'unknown' rather than implying a number was checked.
  phone         TEXT,
  phone_source  TEXT NOT NULL DEFAULT 'unknown', -- tel_link | website_text | manual | unknown
  phone_url     TEXT,                  -- the page that printed the number
  linkedin      TEXT,
  is_primary    INTEGER DEFAULT 0,
  created_at    TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_contact_email ON contacts (email) WHERE email IS NOT NULL;

-- ============ lists ============
CREATE TABLE IF NOT EXISTS lists (
  id            TEXT PRIMARY KEY,
  workspace_id  TEXT NOT NULL REFERENCES workspaces(id),
  name          TEXT NOT NULL,
  filter_json   TEXT,                  -- saved search filter for dynamic lists
  is_dynamic    INTEGER DEFAULT 0,
  created_by    TEXT,
  created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS list_members (
  list_id       TEXT NOT NULL REFERENCES lists(id),
  business_id   TEXT NOT NULL REFERENCES businesses(id),
  added_at      TEXT NOT NULL,
  PRIMARY KEY (list_id, business_id)
);

-- ============ sequences ============
CREATE TABLE IF NOT EXISTS sequences (
  id            TEXT PRIMARY KEY,
  workspace_id  TEXT NOT NULL REFERENCES workspaces(id),
  name          TEXT NOT NULL,
  status        TEXT NOT NULL DEFAULT 'draft', -- draft | active | paused | archived
  send_window   TEXT DEFAULT 'weekdays_9_16',  -- local-time window for the recipient
  stop_on_reply INTEGER DEFAULT 1,
  created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sequence_steps (
  id            TEXT PRIMARY KEY,
  sequence_id   TEXT NOT NULL REFERENCES sequences(id),
  step_order    INTEGER NOT NULL,
  channel       TEXT NOT NULL DEFAULT 'email', -- email | call | linkedin
  delay_days    INTEGER NOT NULL DEFAULT 0,
  subject_template TEXT,
  body_template TEXT,                  -- supports {{variables}} and {{ai_snippet}}
  variant_of    TEXT,                  -- A/B: step id this is a variant of
  variant_weight INTEGER,              -- A/B share; NULL means 1 (even split)
  -- 0 means this arm has been retired after a promotion (LR-16). The row and
  -- every message that names it stay: history is the evidence for the decision.
  is_active     INTEGER NOT NULL DEFAULT 1,
  created_at    TEXT NOT NULL,
  UNIQUE (sequence_id, step_order, variant_of)
);

CREATE TABLE IF NOT EXISTS enrollments (
  id            TEXT PRIMARY KEY,
  sequence_id   TEXT NOT NULL REFERENCES sequences(id),
  business_id   TEXT NOT NULL REFERENCES businesses(id),
  contact_id    TEXT REFERENCES contacts(id),
  status        TEXT NOT NULL DEFAULT 'active', -- active | replied | finished | stopped | bounced | unsubscribed
  current_step  INTEGER NOT NULL DEFAULT 0,
  next_send_at  TEXT,
  stopped_reason TEXT,
  created_at    TEXT NOT NULL,
  UNIQUE (sequence_id, business_id)
);

-- One row per enrollment that is in an A/B test, written the first time the
-- enrollment reaches a step that has variants. Persisting the draw is the
-- difference between a real test and a coin flip per send: a retry, a second
-- worker, or a restart must never move a lead from copy A to copy B halfway
-- through the sequence.
CREATE TABLE IF NOT EXISTS enrollment_variants (
  enrollment_id   TEXT NOT NULL REFERENCES enrollments(id) ON DELETE CASCADE,
  base_step_id    TEXT NOT NULL REFERENCES sequence_steps(id) ON DELETE CASCADE,
  variant_step_id TEXT NOT NULL REFERENCES sequence_steps(id) ON DELETE CASCADE,
  assigned_at     TEXT NOT NULL,
  PRIMARY KEY (enrollment_id, base_step_id)
);

-- Every promotion check leaves a row: what was compared, on how many sends, at
-- what thresholds, and what was decided. "We promoted the winner" without the
-- numbers is the claim this table exists to make impossible to fake, and the
-- `promoted` rows are what makes a re-run a no-op instead of a second promotion.
CREATE TABLE IF NOT EXISTS sequence_decisions (
  id             TEXT PRIMARY KEY,
  workspace_id   TEXT NOT NULL REFERENCES workspaces(id),
  sequence_id    TEXT NOT NULL REFERENCES sequences(id),
  base_step_id   TEXT,                  -- the A/B family this row is about
  step_order     INTEGER,
  decision       TEXT NOT NULL,         -- promoted | no_decision
  reason         TEXT NOT NULL,         -- insufficient_sample | tie | lift_below_bar | promoted
  winner_step_id TEXT,
  loser_step_id  TEXT,
  min_sample     INTEGER NOT NULL,
  min_lift       REAL NOT NULL,
  detail         TEXT NOT NULL,         -- JSON: both arms' numbers and the lift
  created_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_decision_sequence ON sequence_decisions (sequence_id, created_at DESC);

-- ============ messages ============
CREATE TABLE IF NOT EXISTS messages (
  id            TEXT PRIMARY KEY,
  workspace_id  TEXT NOT NULL REFERENCES workspaces(id),
  enrollment_id TEXT REFERENCES enrollments(id),
  contact_id    TEXT REFERENCES contacts(id),
  business_id   TEXT REFERENCES businesses(id),
  direction     TEXT NOT NULL,         -- outbound | inbound
  step_order    INTEGER,
  from_email    TEXT,
  to_email      TEXT,
  subject       TEXT,
  body          TEXT,
  provider_id   TEXT,                  -- Mailgun message id
  provider_status TEXT,                -- accepted | delivered | failed | complained
  failure_reason TEXT,
  in_reply_to   TEXT,                  -- Message-Id we are replying to
  thread_key    TEXT,                  -- normalized subject/refs for threading
  intent        TEXT,                  -- interested | not_interested | wrong_person | ooo | unsubscribe | question | unknown
  snippet_text  TEXT,                  -- the AI snippet actually used
  -- Which A/B arm carried this send: the chosen step's id when the step has
  -- variants (the control arm records its own base id), NULL when it has none.
  -- Without it, reply rates per variant are not reconstructable after the fact.
  variant_step_id TEXT,
  -- Which Mailgun domain carried this message, and what the pool had to say
  -- about it (skipped domains and why). Without this, "which domain burned and
  -- on which leads" is unanswerable after the fact.
  sending_domain TEXT,
  sending_note  TEXT,
  sent_at       TEXT,
  received_at   TEXT,
  -- First time a human opened this message in the Inbox view. NULL means nobody
  -- has read it yet; that is the only honest definition of "unread" available.
  read_at       TEXT,
  created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_msg_thread ON messages (thread_key);
CREATE INDEX IF NOT EXISTS idx_msg_contact ON messages (contact_id, created_at);

-- ============ sending pool ============
-- One Mailgun domain is one reputation: a spam wave, a complaint spike or a
-- blocklisting on the single configured domain stops every campaign at once.
-- A pool splits outbound traffic across domains that are all authenticated in
-- Mailgun, so one bad domain can be disabled while the funnel keeps sending.
-- Rows are global, not per workspace: the domain belongs to the sender.
CREATE TABLE IF NOT EXISTS sending_domains (
  id              TEXT PRIMARY KEY,
  domain          TEXT NOT NULL UNIQUE,  -- bare domain, e.g. mail.acme.com
  provider        TEXT NOT NULL DEFAULT 'mailgun',  -- only mailgun is wired today
  status          TEXT NOT NULL DEFAULT 'enabled',  -- enabled | paused | disabled
  weight          INTEGER NOT NULL DEFAULT 1 CHECK (weight >= 0),
  daily_cap       INTEGER,               -- operator ceiling; NULL = no ceiling.
                                         -- Enforced per domain by
                                         -- app/compliance.py::check_send via
                                         -- app/sending.py: the effective cap
                                         -- for today is min(daily_cap, the
                                         -- warm-up allowance for the domain's
                                         -- age), counted from outbound messages.
  disabled_reason TEXT,                  -- required reading when status != enabled
  -- Activation is the only moment DNS can be checked cheaply, so the row keeps
  -- the sign-off: when the preflight passed (or was overridden) and who did it.
  -- NULL means the domain was enabled before this check existed (LR-10).
  activated_at    TEXT,
  activated_by    TEXT,                  -- operator name/email; NULL if not given
  created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
  id            TEXT PRIMARY KEY,
  message_id    TEXT,
  type          TEXT NOT NULL,         -- delivered | failed | complained | opened | clicked | unsubscribed
  payload       TEXT,
  -- Stable identity of the provider event (Mailgun's own event id, or a digest
  -- of the fields Mailgun repeats on retry). The webhook inserts with
  -- OR IGNORE against a UNIQUE index on this column, so a redelivered event is
  -- stored once and never counted twice into deliverability_daily. NULL for
  -- events this app raises itself (e.g. domain_disabled).
  event_key     TEXT,
  created_at    TEXT NOT NULL
);

-- ============ compliance ============
CREATE TABLE IF NOT EXISTS suppressions (
  id            TEXT PRIMARY KEY,
  workspace_id  TEXT NOT NULL REFERENCES workspaces(id),
  email         TEXT NOT NULL,
  domain        TEXT NOT NULL,
  reason        TEXT NOT NULL,         -- unsubscribed | complained | hard_bounce | manual | legal
  scope         TEXT NOT NULL DEFAULT 'global', -- global | workspace | domain
  note          TEXT,
  created_at    TEXT NOT NULL,
  UNIQUE (workspace_id, email)
);
CREATE INDEX IF NOT EXISTS idx_suppress_domain ON suppressions (domain);

-- ============ AI profile (the "training bar" analogue) ============
CREATE TABLE IF NOT EXISTS ai_profiles (
  id            TEXT PRIMARY KEY,
  workspace_id  TEXT NOT NULL REFERENCES workspaces(id),
  name          TEXT NOT NULL,
  offer         TEXT,
  icp           TEXT,                  -- ideal customer profile
  tone          TEXT DEFAULT 'direct, peer-to-peer, no hype',
  proof_points  TEXT,                  -- JSON array
  banned_phrases TEXT,                 -- JSON array
  corpus_chars  INTEGER DEFAULT 0,     -- size of training material ingested
  readiness     INTEGER DEFAULT 0,     -- 0-100, drives the UI progress bar
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ai_profile_docs (
  id            TEXT PRIMARY KEY,
  profile_id    TEXT NOT NULL REFERENCES ai_profiles(id),
  kind          TEXT NOT NULL,         -- url | file | paste
  label         TEXT,
  content       TEXT NOT NULL,
  char_count    INTEGER NOT NULL,
  created_at    TEXT NOT NULL
);

-- ============ scoring ============
CREATE TABLE IF NOT EXISTS scores (
  business_id   TEXT PRIMARY KEY REFERENCES businesses(id),
  fit_score     INTEGER NOT NULL,      -- 0-100
  demand_score  INTEGER,               -- local search demand for its category
  reach_score   INTEGER,               -- email reachability
  factors       TEXT,                  -- JSON breakdown so we can explain the number
  computed_at   TEXT NOT NULL
);

-- Monthly keyword-volume import (Google Ads Keyword Planner CSV). Until this is
-- populated, scoring.demand_for() falls back to review density as a proxy.
CREATE TABLE IF NOT EXISTS category_demand (
  category      TEXT NOT NULL,
  state         TEXT NOT NULL,
  city          TEXT,
  monthly_volume INTEGER NOT NULL,
  competition   TEXT,                  -- low | medium | high
  seasonality   TEXT,                  -- JSON, 12 monthly index values
  source        TEXT DEFAULT 'keyword_planner',
  fetched_at    TEXT NOT NULL,
  PRIMARY KEY (category, state, city)
);

-- Hermes research queue. The operator types a domain in the dashboard and the
-- row lands here; the Hermes agent worker (scripts/hermes_worker.py) claims it,
-- researches the site with its own tools, and posts the lead + draft back.
-- This is how the UI uses the agent without exposing an agent endpoint to the
-- internet: the worker pulls, it never gets called.
CREATE TABLE IF NOT EXISTS research_queue (
  id            TEXT PRIMARY KEY,
  workspace_id  TEXT NOT NULL REFERENCES workspaces(id),
  domain        TEXT NOT NULL,
  status        TEXT NOT NULL DEFAULT 'pending',  -- pending | claimed | done | error
  attempts      INTEGER NOT NULL DEFAULT 0,
  business_id   TEXT REFERENCES businesses(id),
  kind          TEXT NOT NULL DEFAULT 'client', -- client (research a client's site) | enrich (find a prospect's contacts)
  campaign_id   TEXT REFERENCES campaigns(id),
  payload       TEXT,                  -- JSON, e.g. {name, city, state} for enrich
  profile       TEXT,                  -- JSON research payload from the worker
  draft         TEXT,                  -- JSON {subject, body, grounded_on}
  error         TEXT,
  requested_by  TEXT,
  requested_at  TEXT NOT NULL,
  claimed_at    TEXT,
  finished_at   TEXT,
  -- Progress a human can actually see. A run takes minutes, so silence is
  -- indistinguishable from a dead worker; the worker posts a stage and touches
  -- progress_at while it works, and the UI renders both.
  progress_stage TEXT,
  progress_note  TEXT,
  progress_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_rq_pending ON research_queue (status, requested_at);
CREATE INDEX IF NOT EXISTS idx_rq_ws ON research_queue (workspace_id, requested_at);

-- One row per background worker. The UI can then tell "queued and nobody is
-- coming" apart from "queued and the worker is alive", which is the difference
-- between waiting and knowing the cron is dead.
CREATE TABLE IF NOT EXISTS worker_heartbeat (
  name       TEXT PRIMARY KEY,
  seen_at    TEXT NOT NULL,
  detail     TEXT
);

-- Leads the agent discovered *for* a researched business. The researched domain
-- is the client (the seller); every row here is a company that buys what the
-- client sells, plus the signal that makes them worth contacting now. A lead is
-- only worth keeping if the signal was read somewhere real, so signal_source is
-- the URL the agent actually opened.
CREATE TABLE IF NOT EXISTS research_leads (
  id            TEXT PRIMARY KEY,
  queue_id      TEXT REFERENCES research_queue(id),
  workspace_id  TEXT NOT NULL REFERENCES workspaces(id),
  client_business_id TEXT REFERENCES businesses(id),  -- the researched business
  business_id   TEXT REFERENCES businesses(id),       -- the prospect, once created
  name          TEXT NOT NULL,
  domain        TEXT,
  why_now       TEXT,                  -- one sentence: why contact them this week
  signal_kind   TEXT,                  -- hiring | permit | expansion | review | rfp | license | news | social | other
  signal_detail TEXT,
  signal_source TEXT,                  -- URL the signal was read on
  contact_hint  TEXT,                  -- named person/role found, never a guessed address
  evidence_note TEXT,                  -- why a domain was kept, dropped or rewritten
  discover_attempted_at TEXT,           -- when the crawler last tried this domain
  discover_note TEXT,                  -- what that crawl found (or didn't)
  voice_note    TEXT,                  -- what still read as machine-written in the draft
  fit           INTEGER,               -- 0-100 match to the client's best customer
  created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rlead_client ON research_leads (client_business_id, created_at);
CREATE INDEX IF NOT EXISTS idx_rlead_ws ON research_leads (workspace_id, created_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_rlead_dedupe
  ON research_leads (client_business_id, domain) WHERE domain IS NOT NULL AND domain != '';

-- Search-task queue: steps whose channel is 'call'/'linkedin' land here instead
-- of being sent by email. This is what turns unreachable leads into work.
CREATE TABLE IF NOT EXISTS tasks (
  id            TEXT PRIMARY KEY,
  workspace_id  TEXT NOT NULL REFERENCES workspaces(id),
  enrollment_id TEXT REFERENCES enrollments(id),
  business_id   TEXT REFERENCES businesses(id),
  contact_id    TEXT REFERENCES contacts(id),
  kind          TEXT NOT NULL,         -- call | linkedin | research
  due_at        TEXT,
  notes         TEXT,
  status        TEXT NOT NULL DEFAULT 'open',  -- open | done | skipped
  completed_at  TEXT,
  created_at    TEXT NOT NULL
);

-- Who a prospect is a lead FOR. One row per (client, prospect) pair, because the
-- same company can be a legitimate prospect for two clients (a bank needs both site
-- work and managed IT) while staying a single business row so its contacts and
-- suppression list do not fork. `businesses` stays a pure company registry:
-- ownership lives here, never in a list name or in `source_ref`.
CREATE TABLE IF NOT EXISTS client_leads (
  id                 TEXT PRIMARY KEY,
  workspace_id       TEXT NOT NULL REFERENCES workspaces(id),
  client_business_id TEXT NOT NULL REFERENCES businesses(id),  -- who the outreach is for
  business_id        TEXT NOT NULL REFERENCES businesses(id),  -- the prospect
  fit                INTEGER,                                  -- 0-100 fit against THIS client
  status             TEXT NOT NULL DEFAULT 'new',              -- new | contacted | replied | meeting | won | lost | unfit
  origin             TEXT NOT NULL,                            -- research | import | manual | csv
  research_lead_id   TEXT REFERENCES research_leads(id),       -- the evidence this came from
  assigned_by        TEXT,
  created_at         TEXT NOT NULL,
  updated_at         TEXT NOT NULL,
  UNIQUE (client_business_id, business_id)
);
CREATE INDEX IF NOT EXISTS idx_clead_client ON client_leads (client_business_id, status);
CREATE INDEX IF NOT EXISTS idx_clead_business ON client_leads (business_id);
CREATE INDEX IF NOT EXISTS idx_clead_ws ON client_leads (workspace_id, created_at);

-- Who our clients ARE, independent of whether they have leads yet.
--
-- Clients used to be *implied*: a business counted as a client only because it
-- appeared as `client_business_id` on some lead row. That made the client list a
-- side effect of prospect data — wipe the leads and the clients vanish from the
-- UI, while both client companies reappear in the unassigned bucket looking
-- exactly like prospects. A client is a standing relationship, so it gets its own
-- row: registered when research runs against their site, or added by hand.
CREATE TABLE IF NOT EXISTS workspace_clients (
  id           TEXT PRIMARY KEY,
  workspace_id TEXT NOT NULL REFERENCES workspaces(id),
  business_id  TEXT NOT NULL REFERENCES businesses(id),
  status       TEXT NOT NULL DEFAULT 'active',   -- active | paused | ended
  source       TEXT,                             -- research | manual | seed
  created_at   TEXT NOT NULL,
  UNIQUE (workspace_id, business_id)
);
CREATE INDEX IF NOT EXISTS idx_wclient_ws ON workspace_clients (workspace_id, status);

-- Which workspace brought a prospect in. `businesses` stays a pure company
-- registry (one row per company, shared by every workspace), so import and
-- research ownership lives here instead of on the registry row. Without this a
-- second workspace sees the first workspace's imported prospects in its
-- Unassigned bucket and can email them.
CREATE TABLE IF NOT EXISTS workspace_businesses (
  workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  business_id  TEXT NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
  origin       TEXT NOT NULL DEFAULT 'import',  -- import | research | manual
  created_at   TEXT NOT NULL,
  PRIMARY KEY (workspace_id, business_id)
);
CREATE INDEX IF NOT EXISTS idx_wbusiness_biz ON workspace_businesses (business_id);

-- ---------------------------------------------------------------------------
-- REACH market intelligence (2026-12)
-- ---------------------------------------------------------------------------

-- What a client business actually sells, as structured, correctable data.
--
-- `ai_profiles` is the voice/tone corpus and stays untouched. This table is the
-- answer to "what does this company do and who should it be selling to", and it
-- is editable on purpose: the operator corrects the AI once, and every campaign
-- built afterwards inherits the correction instead of re-guessing.
CREATE TABLE IF NOT EXISTS business_profiles (
  id              TEXT PRIMARY KEY,
  workspace_id    TEXT NOT NULL REFERENCES workspaces(id),
  business_id     TEXT NOT NULL REFERENCES businesses(id),
  version         INTEGER NOT NULL DEFAULT 1,
  status          TEXT NOT NULL DEFAULT 'draft',      -- draft | approved | stale
  description     TEXT,
  services        TEXT,   -- json [{name, detail, evidence_url, confidence}]
  target_markets  TEXT,   -- json [{name, why}]
  icp             TEXT,   -- json {industries[], employee_min, employee_max, titles[], keywords[], exclusions[]}
  pain_points     TEXT,   -- json [str]
  differentiators TEXT,   -- json [str]
  geo             TEXT,   -- json {label, lat, lng, radius_mi, states[]}
  prospect_categories TEXT, -- json [{key, label, weight, why, source}]
  exclusions      TEXT,   -- json {industries[], domains[], names[]}
  source_domain   TEXT,
  generated_by    TEXT,   -- research | agent | manual
  generated_at    TEXT,
  updated_at      TEXT NOT NULL,
  approved_at     TEXT,
  UNIQUE (workspace_id, business_id)
);
CREATE INDEX IF NOT EXISTS idx_bprofile_ws ON business_profiles (workspace_id, status);

-- A saved search. Not a `sequences` row: a campaign is discovery, a sequence is
-- sending, and conflating them is how "pause" starts meaning two things.
CREATE TABLE IF NOT EXISTS campaigns (
  id                 TEXT PRIMARY KEY,
  workspace_id       TEXT NOT NULL REFERENCES workspaces(id),
  client_business_id TEXT NOT NULL REFERENCES businesses(id),
  name               TEXT NOT NULL,
  status             TEXT NOT NULL DEFAULT 'draft',   -- draft|running|paused|done|error
  services           TEXT,   -- json [str] the services being promoted
  industries         TEXT,   -- json [category keys]
  radius_mi          REAL,
  scope              TEXT,   -- json {kind, value, states[], polygon[], label}
  exclusions         TEXT,   -- json {business_ids[], domains[], names[], industries[]}
  min_score          INTEGER NOT NULL DEFAULT 60,
  max_prospects      INTEGER NOT NULL DEFAULT 50,
  search_depth       TEXT NOT NULL DEFAULT 'standard', -- quick|standard|deep
  providers          TEXT,   -- json [osm|places]
  progress           TEXT,   -- json {stage, note, pct, found, scored, kept, at}
  cursor             TEXT,   -- json {state_index} for nationwide continuation
  last_run_at        TEXT,
  last_run_id        TEXT,
  refresh_of         TEXT REFERENCES campaigns(id),
  created_by         TEXT,
  created_at         TEXT NOT NULL,
  updated_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_campaign_ws ON campaigns (workspace_id, status);
CREATE INDEX IF NOT EXISTS idx_campaign_client ON campaigns (client_business_id, created_at);

-- One row per execution. A campaign that "found nothing" is only diagnosable if
-- the run that found nothing kept its stats and the reason it stopped.
CREATE TABLE IF NOT EXISTS campaign_runs (
  id           TEXT PRIMARY KEY,
  campaign_id  TEXT NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
  workspace_id TEXT NOT NULL REFERENCES workspaces(id),
  status       TEXT NOT NULL,          -- running | done | error | partial
  started_at   TEXT NOT NULL,
  finished_at  TEXT,
  providers    TEXT,   -- json {osm: {ok, count, ms, error}, places: {...}}
  stats        TEXT,   -- json {raw, deduped, filtered, scored, kept, signals}
  limitations  TEXT,   -- json [str] coverage/provider limits, shown verbatim
  error        TEXT
);
CREATE INDEX IF NOT EXISTS idx_crun_campaign ON campaign_runs (campaign_id, started_at);
CREATE INDEX IF NOT EXISTS idx_crun_ws ON campaign_runs (workspace_id, started_at);

-- A prospect as it belongs to one campaign. Kept separate from `client_leads`
-- because a campaign can hold a scored, rejected prospect that must never
-- appear in the pipeline, and because two campaigns may score the same company
-- differently.
CREATE TABLE IF NOT EXISTS campaign_prospects (
  id            TEXT PRIMARY KEY,
  campaign_id   TEXT NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
  workspace_id  TEXT NOT NULL REFERENCES workspaces(id),
  business_id   TEXT NOT NULL REFERENCES businesses(id),
  category      TEXT,               -- resolved taxonomy key
  source        TEXT,               -- osm | places | manual
  distance_mi   REAL,
  score         INTEGER,
  classification TEXT,              -- excellent|high|qualified|possible|low
  confidence    TEXT,               -- high|medium|low
  breakdown     TEXT,               -- json {component: {points, max, reason, basis}}
  signal_count  INTEGER NOT NULL DEFAULT 0,
  status        TEXT NOT NULL DEFAULT 'new',  -- new|qualified|rejected|promoted
  notes         TEXT,               -- free-text human note from the review UI
  client_lead_id TEXT REFERENCES client_leads(id),
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL,
  UNIQUE (campaign_id, business_id)
);
CREATE INDEX IF NOT EXISTS idx_cprospect_campaign ON campaign_prospects (campaign_id, score DESC);
CREATE INDEX IF NOT EXISTS idx_cprospect_ws ON campaign_prospects (workspace_id, status);
CREATE INDEX IF NOT EXISTS idx_cprospect_score ON campaign_prospects (score DESC);

-- Evidence. A row here is the only thing allowed to move a score's signal
-- component, and it cannot exist without a URL and a verbatim quote.
CREATE TABLE IF NOT EXISTS lead_signals (
  id                 TEXT PRIMARY KEY,
  workspace_id       TEXT NOT NULL REFERENCES workspaces(id),
  client_business_id TEXT REFERENCES businesses(id),
  business_id        TEXT NOT NULL REFERENCES businesses(id),
  campaign_id        TEXT REFERENCES campaigns(id) ON DELETE CASCADE,
  kind               TEXT NOT NULL,   -- site_gap|hiring|multi_location|expansion|review_volume|category_match|job_posting
  title              TEXT NOT NULL,
  detail             TEXT,
  evidence           TEXT NOT NULL,   -- verbatim quote or audit finding code
  source_url         TEXT NOT NULL,
  origin             TEXT NOT NULL,   -- fact | indicator | assessment
  confidence         TEXT NOT NULL DEFAULT 'medium',
  weight             REAL NOT NULL DEFAULT 1.0,
  observed_at        TEXT NOT NULL,
  created_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_signal_business ON lead_signals (business_id, observed_at);
CREATE INDEX IF NOT EXISTS idx_signal_campaign ON lead_signals (campaign_id, kind);
CREATE INDEX IF NOT EXISTS idx_signal_ws ON lead_signals (workspace_id, created_at);

-- CRM timeline. One table for notes, calls, emails, meetings and stage moves so
-- a prospect's history is a single ordered read instead of a union of five.
CREATE TABLE IF NOT EXISTS activities (
  id            TEXT PRIMARY KEY,
  workspace_id  TEXT NOT NULL REFERENCES workspaces(id),
  business_id   TEXT NOT NULL REFERENCES businesses(id),
  client_business_id TEXT REFERENCES businesses(id),
  kind          TEXT NOT NULL,   -- note | call | email | meeting | status | task
  body          TEXT,
  author        TEXT,            -- operator label, or 'hermes-agent'
  occurred_at   TEXT NOT NULL,
  created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_activity_business ON activities (business_id, occurred_at DESC);
CREATE INDEX IF NOT EXISTS idx_activity_ws ON activities (workspace_id, occurred_at DESC);

-- Geocoding is rate-limited and paid-for by politeness. Cache every answer.
CREATE TABLE IF NOT EXISTS geo_cache (
  key        TEXT PRIMARY KEY,          -- provider:normalised query
  kind       TEXT NOT NULL,             -- geocode | ip | ipinfo
  label      TEXT,
  lat        REAL,
  lng        REAL,
  raw        TEXT,
  provider   TEXT,
  fetched_at TEXT NOT NULL
);

-- Usage metering per tenant. Research costs real money per call, so a plan that
-- says "100 discoveries" must be enforceable from an audit trail.
CREATE TABLE IF NOT EXISTS usage_events (
  id           TEXT PRIMARY KEY,
  workspace_id TEXT NOT NULL REFERENCES workspaces(id),
  kind         TEXT NOT NULL,           -- discovery | enrichment | email | geocode
  qty          INTEGER NOT NULL DEFAULT 1,
  meta         TEXT,
  created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_usage_ws ON usage_events (workspace_id, kind, created_at);

-- ============ deliverability ============
-- One row per (UTC day, sending domain): the raw counts a reputation is made of.
-- Written by the Mailgun delivery-event webhook through app/deliverability.py and
-- read back to decide whether a domain is still fit to send from.
--
-- Why a rollup table and not a query over `events`: the guard runs on every
-- bounce, must not scan the whole event log to do it, and must produce the same
-- answer for the worker and for an operator's ad-hoc query. Counting in SQL is
-- also what makes the numbers survive a restart, which a dict in memory does not.
CREATE TABLE IF NOT EXISTS deliverability_daily (
  date        TEXT NOT NULL,               -- YYYY-MM-DD, UTC day of the event
  domain      TEXT NOT NULL,               -- sending domain, lowercase
  sent        INTEGER NOT NULL DEFAULT 0,  -- provider accepted it
  delivered   INTEGER NOT NULL DEFAULT 0,
  bounced     INTEGER NOT NULL DEFAULT 0,  -- hard (permanent) failures only
  complained  INTEGER NOT NULL DEFAULT 0,
  created_at  TEXT NOT NULL,
  updated_at  TEXT NOT NULL,
  UNIQUE (date, domain)
);
CREATE INDEX IF NOT EXISTS idx_deliv_domain ON deliverability_daily (domain, date);
