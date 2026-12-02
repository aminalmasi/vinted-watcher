#!/usr/bin/env bash
# Working state of the shoe tracker (data/vinted_track.json + data/shoe_bands.json)
# lives as assets of the 'track-state' release, not in git history.
#
# Committing the state twice a cycle cost the repository ~0.45 MB a commit
# (every watched listing's last_seen changes each sweep): 19 MB in the first
# 18 hours of 1.5h cycles, heading for ~80 MB a day at 30-minute cycles with
# a 7-day window. Release assets are outside the repository, so they cost
# nothing there. main keeps one snapshot a day as a backup and for anything
# that reads the file from git.
#
#   load            newest assets -> data/  (falls back to the checkout's copy)
#   save            data/ -> new assets, then prune all but the newest KEEP
#   snapshot-due    exit 0 if main's daily snapshot is due (marks it in state)
#
# A save uploads under a NEW name before deleting anything, so a failed
# upload leaves the previous state in place. Runs of the tracker never
# overlap (concurrency group), so there is one writer.
set -euo pipefail
TAG=${TRACK_STATE_TAG:-track-state}
KEEP=${KEEP:-6}
cd "$(dirname "$0")/.."

valid() { python3 -c 'import json,sys; json.load(open(sys.argv[1]))' "$1" 2>/dev/null; }

ensure_release() {
  gh release view "$TAG" >/dev/null 2>&1 || \
    gh release create "$TAG" --prerelease --title "shoe tracker state" \
      --notes "Working state of the shoe tracker, replaced every cycle. Not a software release." >/dev/null
}

newest() {  # newest asset name with this prefix, or nothing
  gh release view "$TAG" --json assets --jq "[.assets[].name | select(startswith(\"$1-\"))] | sort | last // empty" 2>/dev/null || true
}

case "${1:-}" in
load)
  name=$(newest vinted_track)
  if [[ -z "$name" ]]; then
    echo "state: no release asset yet - using the checkout's data/vinted_track.json"
    exit 0
  fi
  stamp=${name#vinted_track-}
  d=$(mktemp -d)
  for i in 1 2 3; do gh release download "$TAG" -p "$name" -D "$d" --clobber && break; sleep 10; done
  valid "$d/$name" || { echo "state: $name unreadable"; exit 1; }
  mv "$d/$name" data/vinted_track.json
  if gh release download "$TAG" -p "shoe_bands-$stamp" -D "$d" --clobber 2>/dev/null && valid "$d/shoe_bands-$stamp"; then
    mv "$d/shoe_bands-$stamp" data/shoe_bands.json
  fi
  echo "state: loaded $name ($(du -h data/vinted_track.json | cut -f1))"
  ;;
save)
  ensure_release
  valid data/vinted_track.json || { echo "state: refusing to save unreadable state"; exit 1; }
  stamp=$(date -u +%Y%m%dT%H%M%SZ)
  d=$(mktemp -d)
  cp data/vinted_track.json "$d/vinted_track-$stamp.json"
  files=("$d/vinted_track-$stamp.json")
  if [[ -f data/shoe_bands.json ]]; then
    cp data/shoe_bands.json "$d/shoe_bands-$stamp.json"
    files+=("$d/shoe_bands-$stamp.json")
  fi
  ok=0
  for i in 1 2 3; do gh release upload "$TAG" "${files[@]}" --clobber && { ok=1; break; }; sleep 15; done
  [[ $ok == 1 ]] || { echo "state: upload FAILED - previous state kept"; exit 1; }
  echo "state: saved vinted_track-$stamp.json"
  for pre in vinted_track shoe_bands; do
    gh release view "$TAG" --json assets --jq "[.assets[].name | select(startswith(\"$pre-\"))] | sort | reverse | .[$KEEP:] | .[]" |
      while read -r old; do gh release delete-asset "$TAG" "$old" -y >/dev/null && echo "state: pruned $old"; done
  done
  ;;
snapshot-due)
  python3 - <<'EOF'
import json, sys, time
p = "data/vinted_track.json"
st = json.load(open(p))
if time.time() - st.get("snapshot_at", 0) < 20 * 3600:
    sys.exit(1)
st["snapshot_at"] = int(time.time())
json.dump(st, open(p, "w"), separators=(",", ":"))
EOF
  ;;
*)
  echo "usage: $0 load|save|snapshot-due" >&2; exit 2 ;;
esac
