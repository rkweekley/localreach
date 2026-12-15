#!/usr/bin/env bash
# Autonomous issue loop for LocalReach.
#
# One iteration = pick the next eligible backlog issue, let a headless agent implement it
# against its acceptance checklist, prove it with both gates, merge on green, close.
#
# Governed by docs/plans/2026-12-09-autonomous-execution.md. Read that first.
#
#   bash scripts/autopilot.sh --once     # single iteration, prints everything
#   bash scripts/autopilot.sh            # up to MAX_ITER iterations (default 3)
#   touch .autopilot-pause               # halt at the top of the next iteration
#
# Never deploys to production. Never sends mail. Never rotates a secret.

set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PAUSE_FLAG="$ROOT/.autopilot-pause"
LOCK_DIR="$ROOT/.autopilot-lock"
MAX_ITER="${MAX_ITER:-3}"
LOOP_MODEL="${LOOP_MODEL:-}"
HERMES_BIN="${HERMES_BIN:-/home/agent/.local/bin/hermes}"
LOG_PREFIX="[autopilot $(date '+%Y-%m-%d %H:%M:%S')]"

log() { printf '%s %s\n' "$LOG_PREFIX" "$*"; }
die() { log "STOP: $*"; exit 1; }

# --- single-instance guard ---------------------------------------------------
# mkdir is atomic; a stale lock is cleared only if its owner pid is gone.
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
    owner="$(cat "$LOCK_DIR/pid" 2>/dev/null || echo '')"
    if [ -n "$owner" ] && kill -0 "$owner" 2>/dev/null; then
        die "another loop is running (pid $owner)"
    fi
    log "clearing stale lock (pid $owner gone)"
    rm -rf "$LOCK_DIR"
    mkdir "$LOCK_DIR" || die "cannot acquire lock"
fi
trap 'rm -rf "$LOCK_DIR"' EXIT
echo $$ > "$LOCK_DIR/pid"

[ -x "$HERMES_BIN" ] || die "hermes binary not found at $HERMES_BIN"
command -v gh >/dev/null || die "gh not installed"

ITER=0
[ "${1:-}" = "--once" ] && MAX_ITER=1

while [ "$ITER" -lt "$MAX_ITER" ]; do
    ITER=$((ITER + 1))
    log "iteration $ITER/$MAX_ITER"

    if [ -e "$PAUSE_FLAG" ]; then
        log "pause flag present ($PAUSE_FLAG); exiting cleanly"
        exit 0
    fi

    # --- 1. sync -------------------------------------------------------------
    git checkout main >/dev/null 2>&1 || die "cannot check out main"
    if ! git pull --ff-only origin main >/dev/null 2>&1; then
        log "pull --ff-only failed; main has diverged. Needs a human."
        exit 1
    fi
    if [ -n "$(git status --porcelain)" ]; then
        log "working tree not clean; refusing to start an issue on top of it:"
        git status --short
        exit 1
    fi
    HEAD_SHA="$(git rev-parse --short HEAD)"
    log "main at $HEAD_SHA, tree clean"

    # --- 2. pick -------------------------------------------------------------
    PICK_JSON="$(python3 scripts/next_issue.py 2>/tmp/lr-pick.err)"
    PICK_RC=$?
    if [ "$PICK_RC" -eq 3 ]; then
        log "backlog drained — nothing eligible. Reasons:"
        sed 's/^/    /' /tmp/lr-pick.err
        exit 0
    elif [ "$PICK_RC" -ne 0 ] || [ -z "$PICK_JSON" ]; then
        log "picker failed (rc=$PICK_RC):"
        sed 's/^/    /' /tmp/lr-pick.err
        exit 1
    fi

    ISSUE_ID="$(printf '%s' "$PICK_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')"
    ISSUE_NUM="$(printf '%s' "$PICK_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["number"])')"
    ISSUE_TITLE="$(printf '%s' "$PICK_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["title"])')"
    ISSUE_BODY="$(printf '%s' "$PICK_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["body"])')"
    log "picked $ISSUE_ID #$ISSUE_NUM — $ISSUE_TITLE"

    # --- 3. claim ------------------------------------------------------------
    gh issue edit "$ISSUE_NUM" --add-label auto:running --remove-label auto:ready >/dev/null 2>&1
    gh issue comment "$ISSUE_NUM" --body "Autopilot claimed this at \`$HEAD_SHA\`. Branch will be \`issue/${ISSUE_ID,,}-*\`." >/dev/null 2>&1

    BRANCH="issue/${ISSUE_ID,,}-$(printf '%s' "$ISSUE_TITLE" | tr '[:upper:]' '[:lower:]' | tr -cs 'a-z0-9' '-' | sed 's/^-//; s/-$//' | cut -c1-40)"

    # --- 4. work -------------------------------------------------------------
    PROMPT_FILE="$(mktemp)"
    cat > "$PROMPT_FILE" <<PROMPT
You are working autonomously on one GitHub issue in the repository at $ROOT
(repo rkweekley/localreach). Nobody will answer questions. Finish the job or stop cleanly.

ISSUE: #$ISSUE_NUM  [$ISSUE_ID] $ISSUE_TITLE

$ISSUE_BODY

RULES — these are not suggestions:

1. Work only on branch \`$BRANCH\`, cut from the current main ($HEAD_SHA).
   git checkout -b $BRANCH
2. Implement exactly what the acceptance checklist requires. Every box must be true and
   backed by real command output. Do not add out-of-scope features; note them instead.
3. Run the gates for real:
       ./scripts/test.sh
       ./scripts/e2e_local.sh
   If a gate is red, fix the cause and re-run. Never weaken a test to make it pass, never
   delete a failing test, never skip an assertion to get green.
   If you cannot make it green after two genuine attempts, STOP: commit nothing more,
   push the branch if it exists, comment the failure output on issue #$ISSUE_NUM, add
   label auto:blocked, remove auto:running, and exit.
4. Stage exact paths only (\`git add <path>\`). NEVER \`git add -A\` or \`git add .\` —
   virtualenvs live in this tree. .venv-ci/ must never be committed.
5. Commit with an imperative subject and a body explaining why, not just what.
6. gh pr create --base main  (body: the issue body + a short gate result summary)
7. Only if both gates are green and the PR is mergeable:
       gh pr merge <n> --squash --delete-branch
   Then PROVE it: gh pr view <n> --json state  must say MERGED.
8. After a confirmed merge: git checkout main && git pull --ff-only,
   comment the merge sha on issue #$ISSUE_NUM, add label auto:done, remove auto:running,
   then close the issue: gh issue close $ISSUE_NUM --comment "Merged in <pr> (see merge sha above)".
9. NEVER: deploy to production, send real email (DRY_RUN stays 1), read or print a secret,
   integrate a paid vendor, accept any terms, force-push main, or merge a red branch.

PROMPT_FILE_END
PROMPT

    "$HERMES_BIN" -z "$(cat "$PROMPT_FILE")" --yolo --in "$ROOT" \
        ${LOOP_MODEL:+-m "$LOOP_MODEL"} > "$ROOT/.autopilot-iter.log" 2>&1
    AGENT_RC=$?
    rm -f "$PROMPT_FILE"
    log "agent exited rc=$AGENT_RC (full log: .autopilot-iter.log)"

    # --- 5. verify what the agent actually did -------------------------------
    ISSUE_STATE="$(gh issue view "$ISSUE_NUM" --json state,labels -q '.state' 2>/dev/null)"
    LABELS="$(gh issue view "$ISSUE_NUM" --json labels -q '[.labels[].name]|join(",")' 2>/dev/null)"
    log "issue state=$ISSUE_STATE labels=$LABELS"

    case "$LABELS" in
        *auto:blocked*)
            log "$ISSUE_ID blocked itself — not retrying in this run"
            ;;
    esac

    if [ "$ISSUE_STATE" != "CLOSED" ]; then
        log "$ISSUE_ID is still open after the agent finished."

        # Did it at least keep main green? If not, the loop must not continue.
        git checkout main >/dev/null 2>&1 || true
        if ./scripts/test.sh >/tmp/lr-gate.log 2>&1; then
            log "main is still green at $(git rev-parse --short HEAD)"
        else
            log "main is RED after that iteration. Halting so a human can look."
            tail -20 /tmp/lr-gate.log | sed 's/^/    /'
            gh issue comment "$ISSUE_NUM" --body "Autopilot halted: \`scripts/test.sh\` fails on main after this iteration. Human review needed." >/dev/null 2>&1
            exit 1
        fi

        # The agent labelled auto:done (it thinks it merged) but the close step
        # did not land. Self-heal: close it ourselves when main actually advanced
        # past HEAD_SHA this iteration — that is the real proof a merge happened.
        if [[ "$LABELS" == *auto:done* ]] && [ "$(git rev-parse HEAD)" != "$HEAD_SHA" ]; then
            log "$ISSUE_ID merged (auto:done) but left open — closing it."
            gh issue edit "$ISSUE_NUM" --remove-label auto:ready,auto:running >/dev/null 2>&1
            gh issue close "$ISSUE_NUM" --comment "Closed by the autopilot loop: PR merged and main advanced past \`$HEAD_SHA\`." >/dev/null 2>&1
        else
            # No completion signal (no auto:done, or main did not move) — re-queue
            # cleanly for the next run instead of guessing.
            gh issue comment "$ISSUE_NUM" --body "Autopilot finished an iteration but the issue is still open and not marked done. Next run will pick it up unless it is labelled \`auto:blocked\`." >/dev/null 2>&1
            gh issue edit "$ISSUE_NUM" --remove-label auto:running,auto:done --add-label auto:ready >/dev/null 2>&1
            exit 0
        fi
    fi

    log "$ISSUE_ID closed. Next iteration."
done

log "reached iteration bound ($MAX_ITER). Remaining work stays queued for the next run."
