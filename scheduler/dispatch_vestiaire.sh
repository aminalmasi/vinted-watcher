#!/usr/bin/env bash
# Trigger the Vestiaire watcher (vestiaire-watch.yml) from the cluster.
# The workflow's own GitHub schedule ("every 4 hours") fired only 1-3 times a
# day in late November, at hours that missed the 10:00 Rome digest: no digest
# went out on 2026-11-30. GitHub drops scheduled runs under load; cron here
# does not. Sends a trigger only - nothing is fetched from the university IP.
#
# Kill switch: touch /extra/malmasik/vinted_sched/STOP_VESTIAIRE
set -uo pipefail
GH=/extra/malmasik/.local/bin/gh
LOG=/extra/malmasik/vinted_sched/vestiaire.log
STOP=/extra/malmasik/vinted_sched/STOP_VESTIAIRE
log() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $*" >> "$LOG"; }
[[ -f "$STOP" ]] && { log "STOP_VESTIAIRE present - not triggering"; exit 0; }
# One dispatch per slot, however many copies cron starts. On 2026-12-02 the
# crontab held this line twice: both copies started in the same second, both
# saw no run in progress, and two runs each sent the 10:00 digest. A lock
# serialises the copies; the gap check turns the second one away.
exec 9>/extra/malmasik/vinted_sched/vestiaire.lock
flock -n 9 || { log "skip - another copy is dispatching"; exit 0; }
LAST=/extra/malmasik/vinted_sched/last_vestiaire
MIN_GAP_MIN=${VESTIAIRE_MIN_GAP_MIN:-30}
if [[ -f "$LAST" ]]; then
  since=$(( ( $(date +%s) - $(cat "$LAST") ) / 60 ))
  if (( since < MIN_GAP_MIN )); then log "skip - dispatched ${since}m ago"; exit 0; fi
fi
cd /extra/malmasik/vinted || exit 1
state=$("$GH" run list --workflow=vestiaire-watch.yml --limit 1 --json status -q '.[0].status' 2>/dev/null)
if [[ "$state" == "in_progress" ]]; then log "skip - a run is in progress"; exit 0; fi
if "$GH" workflow run vestiaire-watch.yml >/dev/null 2>&1; then
  date +%s > "$LAST"; log "dispatched"
else
  log "dispatch FAILED"
fi
