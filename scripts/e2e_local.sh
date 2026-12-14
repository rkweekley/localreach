#!/usr/bin/env bash
# Local end-to-end gate: boot the real app on a throwaway DB and assert the
# API surface answers. Complements pytest, which never proves the app boots.
#
# Catches the failure mode this project has hit before: a router that exists in
# the tree but is not reachable, or a module written from schema.sql that has
# never served one real request.
set -euo pipefail

cd "$(dirname "$0")/.."
VENV=${LOCALREACH_VENV:-.venv-ci}
PY=$VENV/bin/python
if [ ! -x "$PY" ]; then
  echo "e2e: missing venv ($PY) - run scripts/test.sh first" >&2
  exit 2
fi
unset PYTHONPATH PYTHONHOME

PORT=${E2E_PORT:-8123}
TOKEN=e2e-token
WORK=$(mktemp -d "${TMPDIR:-/tmp}/lr-e2e.XXXXXX")
DB=$WORK/localreach.db
LOG=$WORK/server.log

"$PY" - "$DB" <<'PY'
import pathlib, sqlite3, sys
con = sqlite3.connect(sys.argv[1])
con.executescript((pathlib.Path("db") / "schema.sql").read_text())
con.commit()
con.close()
PY

LOCALREACH_DB="$DB" API_TOKEN="$TOKEN" DRY_RUN=1 \
  "$PY" -m uvicorn app.main:app --host 127.0.0.1 --port "$PORT" >"$LOG" 2>&1 &
SRV=$!

cleanup() {
  kill "$SRV" 2>/dev/null || true
  wait "$SRV" 2>/dev/null || true
  [ "${E2E_KEEP:-0}" = 1 ] && { echo "e2e: kept workdir $WORK"; return 0; }
  rm -rf "$WORK"
}
trap cleanup EXIT

ready=0
for _ in $(seq 1 60); do
  if curl -fsS --max-time 2 "http://127.0.0.1:$PORT/health" >/dev/null 2>&1; then
    ready=1; break
  fi
  sleep 0.25
done
if [ "$ready" != 1 ]; then
  echo "e2e: server never became healthy" >&2
  tail -40 "$LOG" >&2
  exit 1
fi

fail=0
check() { # path expected-codes label
  local path=$1 want=$2 label=${3:-$1} code
  code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 8 \
         -H "Authorization: Bearer $TOKEN" "http://127.0.0.1:$PORT$path")
  case ",$want," in
    *",$code,"*) printf '  ok   %-34s %s\n' "$label" "$code" ;;
    *)           printf '  FAIL %-34s %s (want %s)\n' "$label" "$code" "$want"; fail=1 ;;
  esac
}

check /health                       200           "health"
check /api/discovery/scope-options  200           "discovery scope-options"
check /api/discovery/enrichment/providers 200     "enrichment providers"
# 422 = route is mounted and validating (needs workspace_id). 409 = no workspace
# yet. Both prove wiring; only 404 means the router is missing.
check /api/overview                 200,409,422   "overview"
check /api/messages                 200,409,422   "messages"
check /api/inbox                    200,409,422   "inbox"
check /api/tasks                    200,409,422   "tasks"
# The deliverability rollup answers with the per-domain rates and the reason a
# domain was paused; 200 with no sending pool yet is still a real answer.
check /api/deliverability            200           "deliverability report"

body=$(curl -s --max-time 8 -H "Authorization: Bearer $TOKEN" \
       "http://127.0.0.1:$PORT/api/discovery/scope-options")
case "$body" in
  *'"radii"'*) echo "  ok   scope-options payload" ;;
  *)           echo "  FAIL scope-options payload: ${body:0:160}"; fail=1 ;;
esac

# The default install must ship one keyless provider and zero paid ones, and
# must say so in the payload rather than leaving the caller to guess.
body=$(curl -s --max-time 8 -H "Authorization: Bearer $TOKEN" \
       "http://127.0.0.1:$PORT/api/discovery/enrichment/providers")
case "$body" in
  *'"name":"website"'*)  ;;
  *) echo "  FAIL enrichment payload missing website provider: ${body:0:160}"; fail=1 ;;
esac
case "$body" in
  *'"unavailable":[]'*) echo "  ok   enrichment payload (keyless only)" ;;
  *)                    echo "  FAIL enrichment payload: ${body:0:160}"; fail=1 ;;
esac

# Coverage must be answerable before any workspace exists - 409 ("finish
# onboarding first") is the honest answer, not a 500 and not a zero. The
# payload, when it does answer, must carry the partition the UI renders.
cov_code=$(curl -s -o /tmp/e2e_cov.json -w '%{http_code}' --max-time 8 \
           -H "Authorization: Bearer $TOKEN" \
           "http://127.0.0.1:$PORT/api/discovery/enrichment/coverage")
cov=$(cat /tmp/e2e_cov.json)
case "$cov_code" in
  200) case "$cov" in
         *'"buckets"'*'"contactable_pct"'*) echo "  ok   coverage payload" ;;
         *) echo "  FAIL coverage payload: ${cov:0:200}"; fail=1 ;;
       esac ;;
  409) echo "  ok   coverage before onboarding (409)" ;;
  *)   echo "  FAIL coverage status $cov_code: ${cov:0:200}"; fail=1 ;;
esac
deliv=$(curl -s --max-time 8 -H "Authorization: Bearer $TOKEN" \
        "http://127.0.0.1:$PORT/api/deliverability")
case "$deliv" in
  *'"thresholds"'*'"domains"'*) echo "  ok   deliverability payload" ;;
  *)                            echo "  FAIL deliverability payload: $deliv"; fail=1 ;;
esac
# Activation is gated on DNS, so the live gate only proves the route is wired
# and validates input: a choice of URL is what decides whether a preflight runs,
# and the boot check must not depend on a zone it does not own. 422 on a
# non-domain is the answer that proves both.
act_code=$(curl -s -o /tmp/e2e_act.json -w '%{http_code}' --max-time 8 \
           -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
           -d '{"domain":"not a domain"}' \
           "http://127.0.0.1:$PORT/api/sending-domains/preflight")
case "$act_code" in
  422) echo "  ok   sending-domain preflight route" ;;
  *)   echo "  FAIL sending-domain preflight status $act_code: $(head -c 160 /tmp/e2e_act.json)"; fail=1 ;;
esac
# 404 is the correct answer for an unknown prospect, and it also proves the
# literal path is not shadowed by /prospects/{pid}. The route's presence in the
# schema proves the enrich stage is reachable, not just importable.
check /api/discovery/prospects/no-such-prospect/find-email 404 "find-email stage"
schema=$(curl -s --max-time 8 -H "Authorization: Bearer $TOKEN" \
         "http://127.0.0.1:$PORT/openapi.json")
case "$schema" in
  *'/api/discovery/prospects/{pid}/find-email'*) echo "  ok   find-email in schema" ;;
  *)                                             echo "  FAIL find-email missing from schema"; fail=1 ;;
esac
case "$schema" in
  *'/api/discovery/enrichment/coverage'*) echo "  ok   coverage in schema" ;;
  *)                                      echo "  FAIL coverage missing from schema"; fail=1 ;;
esac
case "$schema" in
  *'/api/deliverability'*) echo "  ok   deliverability in schema" ;;
  *)                       echo "  FAIL deliverability missing from schema"; fail=1 ;;
esac
case "$schema" in
  *'/api/sending-domains/preflight'*) echo "  ok   sending-domain preflight in schema" ;;
  *)                                  echo "  FAIL sending-domain preflight missing from schema"; fail=1 ;;
esac
case "$schema" in
  *'/api/sending-domains"'*) echo "  ok   sending-domain activation in schema" ;;
  *)                         echo "  FAIL sending-domain activation missing from schema"; fail=1 ;;
esac
# Per-variant reporting is the only answer to "which copy won", and it is a
# route nobody reaches unless it is mounted: on the fresh e2e DB it 404s for an
# unknown sequence, so presence in the schema is what proves the wiring.
case "$schema" in
  *'/api/sequences/{sequence_id}/variants'*) echo "  ok   per-variant report in schema" ;;
  *)                                         echo "  FAIL per-variant report missing from schema"; fail=1 ;;
esac
case "$schema" in
  *'/api/workspaces/{workspace_id}'*) echo "  ok   workspace settings PATCH in schema" ;;
  *)                                   echo "  FAIL workspace PATCH missing from schema"; fail=1 ;;
esac

html=$(curl -s --max-time 8 "http://127.0.0.1:$PORT/")
case "$html" in
  *'data-view="overview"'*) echo "  ok   SPA shell" ;;
  *)                        echo "  FAIL SPA shell"; fail=1 ;;
esac
# The inbox is a nav destination, not just a route: if the button is missing the
# view exists but no human can reach it.
case "$html" in
  *'data-view="inbox"'*) echo "  ok   SPA inbox nav entry" ;;
  *)                     echo "  FAIL SPA inbox nav entry"; fail=1 ;;
esac
# The research view is where coverage lives; a route nobody renders is still a
# hidden number.
case "$html" in
  *'id="rsCoverage"'*) echo "  ok   SPA coverage block" ;;
  *)                   echo "  FAIL SPA coverage block"; fail=1 ;;
esac
# Workspace settings live behind a Settings button in the overview header, and
# the no-street-number warning must render before Save, not after a failed POST.
case "$html" in
  *'id="ovSettings"'*'id="setAddrWarn"'*'addressNeedsNumber'*)
    echo "  ok   SPA workspace settings modal" ;;
  *) echo "  FAIL SPA workspace settings modal"; fail=1 ;;
esac

# Settings edits are only reachable through the API, so the live check creates a
# workspace and PATCHes it: cap 0 must clamp to 1 and a city-only address must
# come back as a warning instead of a refusal.
created=$(curl -s --max-time 8 -X POST -H "Authorization: Bearer $TOKEN" \
          -H 'Content-Type: application/json' \
          -d '{"name":"Settings Co","slug":"e2e-settings","physical_address":"Marietta, OH","daily_send_cap":40}' \
          "http://127.0.0.1:$PORT/api/workspaces")
ws_id=$(printf '%s' "$created" | sed -n 's/.*"id":"\([^"]*\)".*/\1/p')
if [ -z "$ws_id" ]; then
  echo "  FAIL workspace create for settings check: ${created:0:160}"; fail=1
else
  patched=$(curl -s --max-time 8 -X PATCH -H "Authorization: Bearer $TOKEN" \
            -H 'Content-Type: application/json' \
            -d '{"physical_address":"Marietta, OH","daily_send_cap":0}' \
            "http://127.0.0.1:$PORT/api/workspaces/$ws_id")
  case "$patched" in
    *'"daily_send_cap":1'*'"warnings":["Physical address has no street number'*)
      echo "  ok   workspace settings PATCH (clamped + warned)" ;;
    *) echo "  FAIL workspace settings PATCH: ${patched:0:240}"; fail=1 ;;
  esac
fi

if [ "$fail" -ne 0 ]; then
  echo "e2e: FAIL" >&2
  tail -40 "$LOG" >&2
  exit 1
fi
echo "e2e: PASS"
