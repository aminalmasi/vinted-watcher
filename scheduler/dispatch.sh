#!/usr/bin/env bash
# Trigger the Vinted tracker from the cluster, because GitHub's own scheduler
# will not.
#
# Measured: a '*/30' cron asks for 48 runs a day and GitHub creates 4-6. None
# are cancelled - they are simply never created. 24h / 6 = 4.0h, which is
# exactly the sweep interval we were stuck at. Raising the cron frequency does
# nothing; scheduled workflows are throttled regardless of what is requested.
#
# Self-chaining inside Actions is also out: GitHub blocks runs triggered by
# GITHUB_TOKEN from starting further runs, so it would need a personal access
# token. A workflow_dispatch from here needs no new credential - gh is already
# authenticated on this machine - and costs one API call.
#
# This sends a trigger and nothing else. No listing pages are fetched from the
# university IP.
set -uo pipefail

GH=/extra/malmasik/.local/bin/gh
REPO_DIR=/extra/malmasik/vinted
WORKFLOW=vinted-track-split.yml
# Outside the repo deliberately: anything inside it risks being swept
# into a commit, which is how a stale state file once reverted 37 sales.
LOG=/extra/malmasik/vinted_sched/dispatch.log
STOP=/extra/malmasik/vinted_sched/STOP_DISPATCH
LAST=/extra/malmasik/vinted_sched/last_dispatch

# Minimum minutes between cycles.
#
# Vinted's budget is SHARED, not per-IP: in every blocked cycle all five or six
# shards are refused in the same minutes on unrelated addresses across
# different /8s, while in a clean cycle all of them succeed. What those jobs
# share is the time window and the Azure ASN every GitHub runner sits in - so
# sharding never bought independent allowances, it just divided one.
#
# Measured share of cycles hitting a 403, by the interval they ran at:
#
#   T=1.53h   7%   <- cleanest observed, this setting
#   T=1.33h  17%
#   T=1.26h  55%
#   T=1.06h  91%
#   T=0.98h  83%
#
# It degrades sharply below ~1.3h, consistent with a shared bucket that needs
# time to refill. 7% is the best measured, not zero - roughly one cycle in
# fourteen still gets refused, and the backoff handles that cheaply.
#
# Note the volume figures quoted earlier were unreliable: they assumed a
# constant ~1,700 requests per cycle, which was not true across days when
# per-cycle bursts differed. The interval and the observed 403 rate are the
# measurements worth pacing on.
#
# 2026-10-27: 92 -> 85. This script runs every 30 minutes, so 92 meant "wait
# for the 120-minute slot" and T drifted to 1.84h; 85 fires on the 90-minute
# slot for the 1.5h the owner asked for. Measured beforehand: 0 refusals in
# the last 15 cycles, 0.03% over the week.
#
# 2026-12-02: 85 -> 25, every 30-minute slot (owner: the real steals sell in
# under 1.5h). With the 3.5-day window a cycle is 8-17 min and ~200 requests,
# so a slot is never still busy. A listing that lives longer than ~38 min (30
# plus the discovery spread) is now always seen; at 90 it was ~98 min.
MIN_GAP_MIN=${VT_MIN_GAP_MIN:-25}

log() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $*" >> "$LOG"; }

# Kill switch: create the STOP file and this stops triggering, no edits needed.
if [[ -f "$STOP" ]]; then
  log "STOP_DISPATCH present - not triggering"
  exit 0
fi

cd "$REPO_DIR" || { log "cannot cd $REPO_DIR"; exit 1; }

# Don't pile up. The workflow has a concurrency group so an extra run would
# only queue, but queued runs get replaced rather than accumulated, and
# triggering while one is mid-flight just churns the queue.
# A run QUEUED far longer than any real queue wait is stuck, not waiting.
# On 2026-11-06 a dispatch returned an error yet GitHub created the run and
# never started it; it stayed "queued" (cancel and force-cancel both refused
# it), and because this check skipped whenever the newest run was queued, the
# steals tracker dispatched nothing for 15 days. So: a queued run older than
# STUCK_MIN is logged, cancelled if GitHub allows, and dispatching goes ahead.
# A run in progress is never touched - the workflow's own timeout ends it.
STUCK_MIN=${STUCK_MIN:-45}
read -r state created run_id <<< "$("$GH" run list --workflow="$WORKFLOW" --limit 1 \
        --json status,createdAt,databaseId -q '.[0] | "\(.status) \(.createdAt) \(.databaseId)"' 2>/dev/null)"
age_min=$(( ( $(date +%s) - $(date -d "${created:-now}" +%s) ) / 60 ))
if [[ ( "$state" == "queued" || "$state" == "pending" ) && $age_min -gt $STUCK_MIN ]]; then
  log "run $run_id $state for ${age_min}m - stuck; cancelling and dispatching anyway"
  "$GH" run cancel "$run_id" >/dev/null 2>&1 || true
elif [[ "$state" == "in_progress" || "$state" == "queued" || "$state" == "pending" ]]; then
  log "skip - a run is already $state"
  exit 0
fi

if [[ -f "$LAST" ]]; then
  since=$(( ( $(date +%s) - $(stat -c %Y "$LAST") ) / 60 ))
  if (( since < MIN_GAP_MIN )); then
    log "skip - only ${since}m since last dispatch (min ${MIN_GAP_MIN}m)"
    exit 0
  fi
fi

# 2026-12-04/05: 6 of ~50 dispatches failed in alternating slots, each costing
# a whole 30-minute cycle, and stderr was thrown away so the reason was lost.
# Now the error is logged and one retry follows 30 s later - unless GitHub
# created the run anyway (it did on 2026-11-06), which a retry would double.
dispatch() { "$GH" workflow run "$WORKFLOW" 2>&1 >/dev/null; }
oneline() { tr '\n' ' ' <<< "$1" | cut -c1-240; }
before=$(date +%s)
if err=$(dispatch); then
  touch "$LAST"
  log "dispatched"
  exit 0
fi
log "dispatch FAILED: $(oneline "$err")"
sleep 30
newest=$("$GH" run list --workflow="$WORKFLOW" --limit 1 --json createdAt -q '.[0].createdAt' 2>/dev/null)
if [[ -n "$newest" ]] && (( $(date -d "$newest" +%s) >= before - 5 )); then
  touch "$LAST"
  log "run exists despite the error - not retrying"
elif err=$(dispatch); then
  touch "$LAST"
  log "dispatched on retry"
else
  log "retry FAILED: $(oneline "$err")"
  exit 1
fi
