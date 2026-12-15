#!/usr/bin/env python3
"""Hermes worker: pull queued domains, research them with the Hermes agent, write back.

The dashboard enqueues a domain; this process claims the row, runs one
``hermes -z`` agent turn (the agent fetches the site with its own tools), and
posts the lead plus a grounded draft to /api/research/queue/<id>/complete.

Pull, not push: nothing on the LocalReach side has to reach this machine, so no
agent endpoint is exposed to the internet and a reboot just resumes on the next
poll.

Environment:
  LOCALREACH_URL    base URL of the app (default http://127.0.0.1:8124)
  LOCALREACH_TOKEN  bearer token, same one the dashboard uses (required)
  WORKSPACE_ID      workspace to drain; auto-detected when exactly one exists
  HERMES_BIN        hermes executable (default "hermes")
  BATCH             items per run (default 1, capped at 5)
  AGENT_TIMEOUT_S   per-item agent budget (default 840)
  DRY_RUN           1 = claim and research but never write back (default 1)

Usage:
  python3 scripts/hermes_worker.py --once
  python3 scripts/hermes_worker.py --once --domain acme.com   # ad-hoc, no queue
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

URL = os.environ.get("LOCALREACH_URL", "http://127.0.0.1:8124").rstrip("/")
TOKEN = os.environ.get("LOCALREACH_TOKEN", "")
WORKSPACE = os.environ.get("WORKSPACE_ID", "")
HERMES = os.environ.get("HERMES_BIN", "hermes")
BATCH = max(1, min(int(os.environ.get("BATCH", "1") or 1), 5))
# A lead-hunting turn measures 200-350s; a bare --domain run must not inherit a
# budget that kills it. The wrapper sets the same value; keep them in step.
TIMEOUT = int(os.environ.get("AGENT_TIMEOUT_S", "840") or 840)
DRY_RUN = (os.environ.get("DRY_RUN", "1") or "1").strip().lower() not in ("0", "false", "no", "off")

PROMPT = """You are a lead researcher working on behalf of a client. Today's domain belongs to the CLIENT: a business that has asked us to find them customers. Its own customers are what we are hunting. Do two jobs in one turn: profile the client, then find OTHER companies that could use the services this client sells right now. Those companies are its leads, and they are the whole point of the turn.

Everything we write goes out under the CLIENT's name, never ours. We are not selling to the client's prospects on our own behalf, and we are never emailing the client.

Domain: {domain}

Read their site first. Work out what they sell, who pays them, and where they work (city/region).

Then hunt for LEADS FOR THEM. A lead is a company that buys what this business sells and shows a signal that they need it now. Think like a local salesperson who reads the town, not like a directory scraper. Signals worth chasing:

- HIRING: they are advertising roles in the trade they would outsource or buy in. A company hiring equipment operators needs excavation. Hiring "marketing coordinator" means they are investing in growth. Check their own /careers, /jobs pages, LinkedIn jobs, Indeed, industry job boards, Facebook posts, Craigslist.
- PERMITS AND FILINGS: new building permits, demolition, rezoning, utility taps, state contractor licence lookups, new LLC registrations, liquor or health licences.
- RFPs AND PUBLIC MONEY: city council agendas, school board minutes, county bid portals, state procurement notices, bid tabulations.
- EXPANSION: new location, new branch, ribbon cutting, franchise opening, press release, acquisition, funding round, "now serving" announcement.
- PAIN: reviews complaining about exactly the problem this business fixes, an outdated website, no online booking, one-star service complaints, a competitor closing.
- EVENT-DRIVEN NEED: storm, hail, flood, freeze, fire, highway project, new subdivision plat, warehouse groundbreaking.
- SUPPLY CHAIN: subcontractors and suppliers publicly listed on a general contractor's project page; vendors named in a permit or bid.
- DIRECTORIES: chamber of commerce member lists, trade association rosters, BBB new members, Yelp/Google "newly opened", local Facebook groups where somebody asks for a recommendation in this trade.
- COMPETITOR OVERFLOW: companies that publicly complain about a competitor or post a job that the competitor just lost.

Rules for leads:
- A lead is a company that would pay this business for the work it sells. Never return a competitor or another firm in the same trade: rivals are not leads.
- Work fast: the whole turn must finish in about five minutes, so cap yourself at 8 lookups. If a lead's signal cannot be confirmed in one or two reads, drop it and move on.
- Each lead must be a real company you found, with a domain where you can. Prefer 3 leads you actually verified over 8 you guessed.
- Every lead needs a signal you READ, not inferred. Put the exact URL you read in signal_source. If you cannot source it, drop the lead.
- why_now is one sentence: what changed, and why that means they need this business this month.
- contact_hint is a named person or role you actually saw (owner, estimator, project manager, office manager) plus where you saw it. Never invent an email address; if you saw a role mailbox only, say so.
- fit is 0-100: how closely this lead matches the customers this business is built to serve.
- To find HIRING leads, search job listings for the client's trade plus its metro: Indeed, ZipRecruiter, Craigslist jobs, the local paper's classifieds, and local Facebook job groups. A company advertising for the trade the client sells is the strongest lead there is, so read the posting and quote the role in signal_detail.
- Do not list the researched business itself, its competitors' obvious aliases, or national chains that will never buy locally.

Also fill `icp`: the best-customer profile in plain words, and `buying_signals`: the trigger events that make that customer act.

Rules for the profile:
- Only state facts you actually read on that site. Never invent an email address or phone number.
- `service_area` is "City, ST" when the site names one; leave it "" if it does not.
- `what_they_do` is one plain sentence a stranger would understand.
- `talking_point` is one specific, quotable detail from the site that proves a human looked at it.
- `draft` is the client's reusable FIRST TOUCH TEMPLATE: it will be used for any lead that arrives without its own per-lead email, so it is written by the client to a prospect they have not met. Address it to a company in general terms and use {{business_name}} and {{city}} as placeholders where a name belongs. 50-90 words, first person plural as the client, one sentence on what the client does, one low-friction question. No em dashes, no "I hope this finds you well", no flattery, no numbers or facts you did not read. Sign with the researched business's own name.
- The template is never addressed to the researched business and never offers what WE do. It is their voice, their offer, their signature.
- The subject is 6 words max, specific, no clickbait, no colon. Keep company and place names capitalized.

Rules for the email on each lead — this is the part that gets sent:
- Write `email` as if you work at the researched business, selling what it sells, to THAT lead. Not us to them: them to the lead.
- Open with the signal you actually read, in the first sentence: the role they are hiring for, the permit, the expansion, the review. Quote one concrete detail so they know a person read it.
- Then one sentence connecting that signal to what the researched business does. Then one low-friction question that a busy owner could answer in a line.
- 50-90 words, 3-5 sentences, two short paragraphs at most. Plain language.
- Never invent a fact, a number, a project name, or a person. If you did not read it, do not write it. Never claim you worked with them before.
- Sign as the researched business's own name, not as Ryan, because this is their email going out under their name.

SOUND LIKE A PERSON, NOT A MODEL. This is the difference between a reply and a delete:
- Vary sentence length on purpose. Put a six-word sentence next to a twenty-five-word one. An email where every sentence runs 15-20 words is the loudest sign a machine wrote it.
- Write the way people talk: contractions (we're, it's, you're), plain verbs, one idea per sentence.
- One question in the entire email. Two asks is no ask.
- Do not restate the email at the end. Finish on the question, then sign.
- Never use a three-item list ("fast, reliable, and secure"). Say the one thing that matters, or two.
- Do not compliment them: no "impressive", "exciting", "great work", "congrats". Flattery is the second-loudest tell.
- Vary how each lead's email opens. If four of these start "Saw that ...", they read as mail-merge. Mix it: the signal itself, the consequence of it, or the question first.
- Banned outright: em dashes, exclamation marks, "I hope this finds you well", "I wanted to reach out", "just checking in", "quick question", "let me know your thoughts", "touch base", "streamline", "leverage", "robust", "seamless", "elevate", "unlock", "empower", "cutting-edge", "comprehensive", "delve", "navigate the landscape", "in today's fast-paced", "not just X, but Y".
- A machine check runs on every draft after you write it: em dashes, filler openers, tell-words, three-item lists, more than one question, flat sentence rhythm and near-duplicate openings across the batch all get flagged for a human. Write it clean the first time.
- Subject: 3-6 words, lowercase fine, about their signal, no colon, no clickbait, no "Quick question", no slogan. Keep company and place names capitalized.

Example of the same email written badly and well. Bad: "Hi there, I hope this finds you well. Saw that Legacy740 opens at 220 Third Street the first week of December, with a 24-hour gym and a nurse practitioner-led clinic sharing one building. If the network is going in as part of the buildout, we can test the circuits before the doors open. We are a Marietta IT firm that keeps small offices running — fast, reliable, and secure. Who is handling the network and computers for the new space?"
Good: "Hi there, A 24-hour gym and a clinic in the same building on Third Street. Two sets of computers, two sets of records, one address, and nobody on site at 2am if the wifi drops. We do IT for small offices around Marietta, mostly the part where the wifi, the cameras and the card reader all have to keep working on a Saturday. Who's handling that for the new space?"

Rules for `draft`, the client's reusable template: 50-90 words, first person plural as the client, one sentence on what the client does, one low-friction question, {{business_name}} and {{city}} as placeholders. Same bans as above: no em dashes, no filler openers, no flattery, no three-item lists, no facts you did not read. Sign as the researched business.

Return ONLY this JSON object, no prose, no code fence:
{{"profile": {{"business_name": "", "what_they_do": "", "industry": "", "customers": "", "service_area": "", "talking_point": "", "services": [], "differentiators": [], "emails": [], "phones": [], "icp": "", "buying_signals": [], "url": "https://{domain}", "domain": "{domain}"}}, "leads": [{{"name": "", "domain": "", "why_now": "", "signal_kind": "hiring|permit|expansion|review|rfp|license|news|social|other", "signal_detail": "", "signal_source": "https://...", "contact_hint": "", "fit": 80, "email": {{"subject": "", "body": ""}}}}], "draft": {{"subject": "", "body": "", "grounded_on": ""}}}}"""


ENRICH_PROMPT = """You are an OSINT contact researcher. Find a real, reachable contact for a business so a salesperson can make first contact: a phone, an email, or a named decision-maker. Work the steps in order; a phone you actually saw beats an email you are guessing at.

Business name: {name}
City / state: {city}

STEP 1 - Official website. Search: "{name}" "{city}" official site  (or "{name}" "{city}"). The real domain they control.

STEP 2 - Facebook / social. Rural churches and small shops often have ONLY a Facebook page. Search: site:facebook.com "{name}"  and  "{name}" facebook. A phone or email on their own page is real.

STEP 3 - Directories. Phones live here. Search any of: "{name}" yellowpages  /  "{name}" manta  /  "{name}" bbb  /  "{name}" chamber of commerce  /  "{name}" yelp  /  "{name}" google maps. A directory listing's phone number is real.

STEP 4 - State/professional registry. If this is a licensed practice (medical, dental, law, accounting, veterinary, pharmacy, funeral), search: "{name}" license  or  "{name}" board  or  "{name}" registry. State licence pages list address + phone, sometimes email.

STEP 5 - News / bulletins / church directory. Search: "{name}" "@"  or  "{name}" email  or  "{name}" "contact us". Local news, church bulletins and community calendars often print a real contact email.

STEP 6 - WHOIS / RDAP. If you found a domain but no email, look up the registrant (run `whois <domain>` in the terminal, or fetch https://rdap.org/domain/<domain>). Report a registrant email only if it is actually shown (many are privacy-redacted now).

STEP 7 - Verified email pattern (last resort). Once you have the real domain, you may report info@<domain> or office@<domain> ONLY if you saw that exact address printed somewhere (their site, Facebook, a directory, a news article). Never invent a firstname.lastname@domain guess.

Rules:
- Report ONLY what you actually read on a page. Never invent a website, phone, email, or name - leave the field empty if you could not confirm it.
- A phone/email on the business's own site, their own Facebook page, an official directory, or a state licence page is real. A random lead-aggregator that scrapes others is not.
- phone: ONLY the number, E.164 (+1XXXXXXXXXX). No notes, ranges, or "per site" text. email: ONLY the bare address, no display names.
- If the business has no web presence at all, put what you DID find (a Facebook page, a directory phone, or "nothing") in notes and set found accordingly - that is still useful signal.
- Cap yourself at 12 lookups.

Return ONLY this JSON object, no prose, no code fence:
{{"profile": {{"business_name": "", "website": "", "domain": "", "phone": "", "email": "", "contact_name": "", "contact_role": "", "found": true, "evidence": "", "notes": ""}}}}"""


def log(msg: str) -> None:
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


TRANSIENT = ("service_draining", "gateway draining", "connection refused", "temporarily unavailable")


def call(method: str, path: str, payload: dict | None = None) -> dict:
    if not TOKEN:
        raise SystemExit("LOCALREACH_TOKEN is not set")
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        f"{URL}{path}", data=data, method=method,
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode(errors="replace")[:400]
        raise RuntimeError(f"{method} {path} -> HTTP {exc.code}: {body}") from exc


class Ticker(threading.Thread):
    """Repeat a progress post while a long step runs.

    A single agent turn can take minutes and prints nothing until it ends, so
    the run would otherwise be silent from claim to complete - indistinguishable
    from a dead worker. The ticker keeps progress_at fresh so the UI can show
    "still alive, N seconds since last sign of life" instead of nothing.
    """

    def __init__(self, qid: str, stage: str, note: str, every: int = 20) -> None:
        super().__init__(daemon=True)
        self.qid, self.stage, self.note, self.every = qid, stage, note, every
        self._stop = threading.Event()

    def run(self) -> None:
        while not self._stop.wait(self.every):
            progress(self.qid, self.stage, self.note)

    def stop(self) -> None:
        self._stop.set()


def progress(qid: str, stage: str, note: str | None = None) -> None:
    """Tell the queue what the worker is doing. Never fatal."""
    if DRY_RUN or not qid:
        return
    try:
        call("POST", f"/api/research/queue/{qid}/progress", {"stage": stage, "note": note})
    except Exception as exc:  # noqa: BLE001 - a lost update is not a lost run
        log(f"progress update failed - {exc}")


def heartbeat(detail: str) -> None:
    """Tell the queue a worker exists at all, so an idle page can say so."""
    if DRY_RUN:
        return
    try:
        call("POST", "/api/research/heartbeat", {"name": "hermes", "detail": detail[:200]})
    except Exception as exc:  # noqa: BLE001 - liveness is advisory
        log(f"heartbeat failed - {exc}")


def resolve_workspace() -> str:
    if WORKSPACE:
        return WORKSPACE
    raw = call("GET", "/api/workspaces")
    spaces = raw if isinstance(raw, list) else (raw.get("workspaces") or raw.get("items") or [])
    if len(spaces) != 1:
        raise SystemExit(
            "Set WORKSPACE_ID: found "
            + (f"{len(spaces)} workspaces" if spaces else "no workspaces")
        )
    return spaces[0]["id"]


def extract_json(text: str) -> dict:
    """The agent may wrap JSON in prose or a fence; take the first balanced object."""
    if not text:
        raise ValueError("agent returned nothing")
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    candidates = [fenced.group(1)] if fenced else []
    candidates.append(text)
    for blob in candidates:
        start = blob.find("{")
        while start != -1:
            depth = 0
            for i in range(start, len(blob)):
                if blob[i] == "{":
                    depth += 1
                elif blob[i] == "}":
                    depth -= 1
                    if depth == 0:
                        try:
                            parsed = json.loads(blob[start : i + 1])
                        except json.JSONDecodeError:
                            break
                        if isinstance(parsed, dict) and "profile" in parsed:
                            return parsed
                        break
            start = blob.find("{", start + 1)
    raise ValueError("no JSON object with a 'profile' key in the agent output")


def research_with_agent(domain: str, prompt: str | None = None) -> dict:
    """One agent turn. A draining gateway is a restart, not a failure - retry it."""
    prompt = prompt or PROMPT.format(domain=domain)
    last = ""
    for attempt, pause in enumerate((0, 20, 45), start=1):
        if pause:
            log(f"{domain}: {last} - waiting {pause}s (attempt {attempt})")
            time.sleep(pause)
        started = time.time()
        proc = subprocess.run(
            [HERMES, "-z", prompt],
            capture_output=True, text=True, timeout=TIMEOUT,
        )
        took = round(time.time() - started, 1)
        if proc.returncode != 0:
            last = f"hermes exited {proc.returncode}: {(proc.stderr or proc.stdout)[-300:]}"
            if any(mark in last.lower() for mark in TRANSIENT) and attempt < 3:
                continue
            raise RuntimeError(last)
        result = extract_json(proc.stdout)
        log(f"{domain}: agent finished in {took}s")
        return result
    raise RuntimeError(last or "agent failed")


def _handle_enrich(item: dict) -> None:
    qid = item["id"]
    payload = item.get("payload") or {}
    name = (payload.get("name") or "").strip()
    city = " ".join(x for x in [payload.get("city"), payload.get("state")] if x)
    label = f"{name} {city}".strip() or item.get("domain") or "?"
    log(f"enrich {qid} {label}")
    progress(qid, "reading", f"searching for {label}")
    ticker = Ticker(qid, "reading", f"searching for {label}")
    ticker.start()
    try:
        result = research_with_agent(label, prompt=ENRICH_PROMPT.format(name=name, city=city))
    except subprocess.TimeoutExpired:
        ticker.stop()
        if not DRY_RUN:
            call("POST", f"/api/research/queue/{qid}/complete",
                 {"status": "error", "error": f"agent timed out after {TIMEOUT}s"})
        log(f"{label}: timed out")
        return
    except Exception as exc:  # noqa: BLE001 - reported to the queue, not raised
        ticker.stop()
        if not DRY_RUN:
            call("POST", f"/api/research/queue/{qid}/complete",
                 {"status": "error", "error": str(exc)})
        log(f"{label}: failed - {exc}")
        return
    ticker.stop()
    progress(qid, "saving", "storing contact info")
    profile = result.get("profile") or {}
    profile["used_llm"] = True
    log(f"{label}: found={profile.get('found')} website={profile.get('website')}"
        f" phone={profile.get('phone')} email={profile.get('email')}")
    if DRY_RUN:
        log(f"{label}: DRY_RUN=1, not writing back")
        return
    done = call("POST", f"/api/research/queue/{qid}/complete", {"status": "done", "profile": profile})
    log(f"{label}: written back, status={done['item']['status']}")


def handle_item(item: dict) -> None:
    if item.get("kind") == "enrich":
        _handle_enrich(item)
        return
    qid, domain = item["id"], item["domain"]
    log(f"claim {qid} {domain}")
    progress(qid, "reading", f"the agent is reading {domain}")
    ticker = Ticker(qid, "reading", f"the agent is reading {domain}")
    ticker.start()
    try:
        result = research_with_agent(domain)
    except subprocess.TimeoutExpired:
        ticker.stop()
        if not DRY_RUN:
            call("POST", f"/api/research/queue/{qid}/complete", {"status": "error", "error": f"agent timed out after {TIMEOUT}s"})
        log(f"{domain}: timed out")
        return
    except Exception as exc:  # noqa: BLE001 - reported to the queue, not raised
        ticker.stop()
        if not DRY_RUN:
            call("POST", f"/api/research/queue/{qid}/complete", {"status": "error", "error": str(exc)})
        log(f"{domain}: failed - {exc}")
        return
    ticker.stop()
    progress(qid, "saving", "storing the profile, the leads and the draft")
    profile = result.get("profile") or {}
    # The Hermes agent structured this profile with a model, so say so: the
    # UI otherwise labels agent output "page only" and understates the work.
    profile["used_llm"] = True
    leads = [x for x in (result.get("leads") or []) if isinstance(x, dict)]
    profile["leads"] = leads
    draft = result.get("draft") or None
    log(f"{domain}: {profile.get('business_name')!r} | {len(profile.get('services') or [])} services"
        f" | emails={profile.get('emails')} | draft={'yes' if draft else 'no'}"
        f" | leads={len(leads)}")
    for lead in leads[:8]:
        log(f"{domain}:   lead {lead.get('name')!r} signal={lead.get('signal_kind')}"
            f" fit={lead.get('fit')} src={lead.get('signal_source')}")
    if DRY_RUN:
        log(f"{domain}: DRY_RUN=1, not writing back. Payload: {json.dumps(result)[:600]}")
        return
    done = call("POST", f"/api/research/queue/{qid}/complete",
                {"status": "done", "profile": profile, "draft": draft})
    log(f"{domain}: written back, status={done['item']['status']}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="single pass instead of polling")
    ap.add_argument("--domain", help="research one domain directly, skipping the queue")
    args = ap.parse_args()

    if args.domain:
        print(json.dumps(research_with_agent(args.domain), indent=2))
        return 0

    ws = resolve_workspace()
    log(f"worker start url={URL} workspace={ws} batch={BATCH} dry_run={DRY_RUN}")
    # Announce before the first claim: a page opened while the queue is empty
    # should still be able to say the worker is alive.
    heartbeat("idle - looking for queued work")

    while True:
        try:
            got = call("POST", "/api/research/queue/claim", {"workspace_id": ws, "limit": BATCH})
        except Exception as exc:  # noqa: BLE001 - keep polling through transient errors
            log(f"claim failed - {exc}")
            if args.once:
                return 1
            heartbeat("idle - claim failed, retrying")
            time.sleep(30)
            continue
        items = got.get("claimed") or []
        if not items:
            if args.once:
                log("queue empty")
                return 0
            heartbeat("idle - queue empty")
            time.sleep(20)
            continue
        heartbeat(f"working on {len(items)} item(s)")
        for item in items:
            handle_item(item)
            heartbeat("idle - looking for queued work")
        if args.once:
            return 0


if __name__ == "__main__":
    sys.exit(main())
