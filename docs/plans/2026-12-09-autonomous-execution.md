# Autonomous execution plan — LocalReach

Written 2026-12-09. Governs the issue backlog in `backlog-2026-12.json` and the loop in
`scripts/autopilot.sh`. Read this before changing either.

## 1. Why this exists

The gap analysis established that LocalReach's weakness is not the AI and not the data
model. It is the funnel: prospects exist without contact data, replies arrive with no
surface to read them, one sending domain carries all risk, and nothing enforces the test
suite. None of that needs a decision from Ryan — it needs a loop that picks the next
issue, implements it, proves it, and moves on.

The loop exists so that "what should I work on" stops being a question.

## 2. What autonomy does and does not mean

The loop may, without asking:

- create a branch, write code, write tests, refactor within the issue's stated scope
- run the gates, fix what they catch, commit and open a PR
- merge its own PR **when both gates pass and no merge conflict exists**
- close the issue and move to the next one

The loop may not, without asking:

- deploy to production (separate, deliberate step)
- execute a destructive migration or drop data
- rotate, read or transmit any secret
- integrate a paid third-party vendor or accept terms on Ryan's behalf
- send real outbound email or contact a real prospect
- touch issues labelled `auto:needs-human`

Production is touched by a human. Everything before that is automated.

## 3. Baseline facts this plan is built on

Verified 2026-12-09, not taken from the README:

| Fact | Value |
|---|---|
| Repo | `rkweekley/localreach`, public, default branch `main` |
| HEAD at plan time | `56ebdb4` (PR #1 squash — discovery engine landed) |
| Tests | 230 passed via `scripts/test.sh` |
| E2E | `scripts/e2e_local.sh` exit 0 |
| CI | **none** — `.github/workflows/` does not exist |
| Production | `reach.cyberalsolutions.com`, serves a build with **no** `/api/discovery/*` |
| Tracker | GitHub Issues via `gh` (authenticated as `rkweekley`) |
| Scheduler | `crontab` at `/usr/bin/crontab` (fallback if no CI runner) |

The environment trap that wasted the most time: the shell exports a **Python 3.14**
`PYTHONPATH` that shadows the repo venv and produces a bogus `pydantic_core` ImportError.
`scripts/test.sh` unsets `PYTHONPATH`/`PYTHONHOME` and is the only supported way to run
tests. Never invoke pytest directly.

## 4. The gate

Two commands, both must pass, both run before any merge:

```
./scripts/test.sh        # unit — 230+ tests, ~4 s
./scripts/e2e_local.sh   # boots the app on a throwaway DB + token, asserts real endpoints
```

Why two: pytest alone proved the discovery engine importable while it was entirely absent
from `origin/main`. The e2e script boots uvicorn against `db/schema.sql`, generates a
token, and asserts `/health`, `/api/discovery/scope-options` (200 with a real payload),
`/api/overview`, `/api/messages`, `/api/tasks`. It caught a wrong assumption on its first
real run.

Accepted statuses in e2e are `200, 409, 422` — 422 means mounted and validating, 409 means
no workspace yet. Only 404 proves a router is missing.

A gate that has not been executed is not a gate. Every issue's verify step is these two
commands, run for real.

## 5. The loop

One iteration, in order:

1. **Sync.** `git checkout main && git pull --ff-only`. Never `git reset --hard` — a safety
   layer blocks it and the failure is silent.
2. **Pick.** Read `backlog-2026-12.json`. Eligible = `ready: true`, every `depends_on` id
   has a closed issue, and status is not already `auto:done`/`auto:running`. Order by
   priority (`p0` → `p1` → `p2`), then wave, then id.
3. **Claim.** Set the issue label `auto:running` and post a comment with the branch name.
   Two loops must never claim the same issue.
4. **Branch.** `git checkout -b issue/<id>-<slug>` off `main`.
5. **Implement** to the issue's acceptance checklist. Not less — an unticked box is a
   failure — and not more. Out-of-scope items go in a new issue, not into the diff.
6. **Prove.** Run both gates. If red, fix and re-run. If still red after a genuine attempt,
   push the branch, comment the failure output on the issue, drop `auto:running`, add
   `auto:blocked`, and stop. A blocked issue is information; a force-merged red branch is
   damage.
7. **Commit.** Stage exact paths (`git add <path> …`). Never `-A`: two virtualenvs live in
   this tree and `.venv-ci/` was once unignored. Conventional message, imperative subject,
   body states what changed and why.
8. **PR.** `gh pr create --base main`, body = the issue body plus gate output summary.
9. **Merge** when gates are green and the PR is mergeable: `gh pr merge <n> --squash
   --delete-branch`. Then confirm with `gh pr view <n> --json state` → `MERGED`. The CLI has
   printed nothing on success before; absence of error is not proof.
10. **Close.** Comment the merge commit sha on the issue, add `auto:done`, remove
    `auto:running`. Delete the local branch.
11. **Next iteration.** Re-sync and pick again. Never build a second issue on an unmerged
    first — dependencies assume `main` contains them.

### Stop conditions

The loop halts and leaves a comment on the tracking issue when:

- two consecutive iterations end `auto:blocked` on the same issue
- a gate fails after a fix attempt (never retry blindly more than once)
- a merge conflict touches a file the issue did not claim
- any acceptance criterion would require a secret, a payment, a DNS change, or a
  production deploy
- more than 6 issues are merged in one run (sanity bound; a human should look at `main`)

## 6. Backlog shape

19 issues across 6 waves. Waves are ordered by value per unit of risk, not by ease.

| Wave | Theme | Issues | Why first |
|---|---|---|---|
| 1 | Enrichment | LR-01 … LR-06 | Without emails the product sends nothing. Highest revenue impact. |
| 2 | Deliverability | LR-07 … LR-10 | One domain = one incident ends the funnel. Cheapest risk reduction. |
| 3 | Operator surface | LR-11 … LR-13 | Replies are already arriving and nobody sees them. |
| 4 | Experiments | LR-14 … LR-16 | `variant_of` exists unused; A/B is table stakes against Resquared. |
| 5 | Reporting | LR-17 | Competitors ship a weekly digest; ours would be honest. |
| 6 | Auth | LR-18, LR-19 | Real security work. Human-gated, queued last. |

Waves 1–5 are loop-eligible (`ready: true`). Wave 6 is created with
`auto:needs-human` and is skipped by the loop.

Rationale for the sentinel gap: **LR-01 comes before LR-02** because provenance columns
must exist before anything writes to them. Enrichment without an evidence ledger would be
guessing with extra steps — the opposite of the product's differentiation.

## 7. What stays human

- Production deploys. The loop merges to `main`; shipping is a separate deliberate act.
- Wave 6 (auth, workspace scoping) — design review first.
- Any vendor integration or licensing decision. Google Maps Platform §3.2.3(a)(iii) and
  Foursquare Places forbid storing business names for a lead database; any "buy a 14M
  business list" idea is blocked by contract, not by effort.
- Any change to sending a real prospect. `DRY_RUN=1` remains the default.

## 8. Invariants the loop must never break

Carried verbatim from the operations runbook, because they are the product:

- A disabled provider is **unavailable**, never a source that returned zero results.
- Large radii are **tiled, never shrunk**; incomplete coverage is reported in
  `campaign_runs.limitations` with the radius actually searched.
- Signals are evidence-or-nothing: every `lead_signals` row carries `evidence` and
  `source_url`. A check that did not run is "not performed", not scored zero.
- Scoring is fixed-weight and additive; `score` is the sum of `breakdown`, never re-adjusted.
- Discovery never clobbers curated data; re-runs are idempotent via
  `campaign_prospects UNIQUE (campaign_id, business_id)`.
- A module authored from reading `db/schema.sql` is **unverified, not written** — exercise
  one real request per endpoint before calling a router wired.
- Declare literal path segments before parameterised ones (`/prospects/export.csv` above
  `/prospects/{pid}`); Starlette matches in declaration order.
- Deploy never rotates secrets. `UNSUB_SECRET` rotation kills unsubscribe links already in
  inboxes.
- No open-tracking pixel. This is deliberate — do not add it as a "gap".

## 9. Operating it

Create the backlog once:

```
python3 scripts/create_issues.py --dry-run   # inspect
python3 scripts/create_issues.py             # create, label, order
```

Run the loop manually to watch one iteration:

```
bash scripts/autopilot.sh --once
```

Run it on a schedule:

```
crontab -e
*/45 * * * * cd /home/agent/workspace/localreach && bash scripts/autopilot.sh >> ~/localreach-autopilot.log 2>&1
```

Stop everything:

```
touch .autopilot-pause      # the loop exits at the top of its next iteration
```

Inspect: `gh issue list --label auto:running`, `--label auto:blocked`, `--label auto:done`.
State lives in the issues and in the git history — not in a database I have to remember to
back up.

## 10. Definition of done for one issue

An issue is done when all of these are true, in this order:

1. every acceptance box is ticked and each one is backed by something a command produced
2. `scripts/test.sh` passes with the new tests included
3. `scripts/e2e_local.sh` passes
4. the PR is merged and `gh pr view <n>` says `MERGED`
5. `main` is pulled locally and clean
6. the issue is closed with the merge sha in a comment

## 11. Success measure

Not "issues closed". These:

- **contactable prospects / total prospects** rising (wave 1)
- **sending domains enabled** > 1 with healthy bounce rates (wave 2)
- **replies read within a day** — possible at all once wave 3 lands
- **a variant decision made on data** rather than on vibes (wave 4)
- **tests on `main` green on a fresh clone**, without my machine (needs CI, see §12)

## 12. Known gap in the plan itself

There is still no CI. The gates run on this machine and their result is trusted because the
loop runs them. That is enough for one operator and not enough for two. Porting
`scripts/test.sh` to a GitHub Actions workflow is the honest first follow-up — it turns the
gate into something the repository enforces rather than something I remember to run. It is
deliberately left out of wave 1 so the loop's first act is revenue-facing rather than
infrastructure.
