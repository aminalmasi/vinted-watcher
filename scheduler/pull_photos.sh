#!/usr/bin/env bash
# Collect the photo packs the shoe tracker's 'photos' job leaves on GitHub.
#
# This talks to GitHub only. Every Vinted and CDN request happens on Actions;
# the cluster just downloads the sealed artifact, opens it with the key that
# matches the ARCHIVE_KEY repository secret, and files the photos.
#
# Artifacts live 7 days, so an hourly cron (or a missed day) loses nothing.
# Kill switch: touch $DEST/STOP_PULL
set -uo pipefail

GH=/extra/malmasik/.local/bin/gh
REPO=aminalmasi/vinted-watcher
DEST=/extra/malmasik/vinted_photos          # outside the repo: gigabytes, and private
KEY=$DEST/archive.key
LEDGER=$DEST/pulled_runs.txt
LOG=$DEST/pull.log
OUT=$DEST/vinted
SEAL=(-aes-256-cbc -pbkdf2 -iter 200000 -md sha256)

log() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $*" >> "$LOG"; }

[[ -f $DEST/STOP_PULL ]] && exit 0
[[ -s $KEY ]] || { log "no key at $KEY"; exit 1; }
exec 9>"$DEST/pull.lock"
flock -n 9 || exit 0
mkdir -p "$OUT/thumbs" "$OUT/sold"
touch "$LEDGER"

list=$("$GH" api "repos/$REPO/actions/artifacts?name=photos&per_page=100" \
        -q '.artifacts[] | select(.expired == false) | "\(.workflow_run.id)"' 2>&1) \
  || { log "artifact list FAILED: $(tr '\n' ' ' <<< "$list" | cut -c1-200)"; exit 1; }

got=0
for rid in $(sort -n <<< "$list"); do
  grep -qx "$rid" "$LEDGER" && continue
  tmp=$(mktemp -d "$DEST/.pull.XXXXXX")
  if "$GH" run download "$rid" -R "$REPO" -n photos -D "$tmp" >/dev/null 2>&1 \
     && ARCHIVE_KEY=$(<"$KEY") openssl enc -d "${SEAL[@]}" -pass env:ARCHIVE_KEY \
          -in "$tmp/photos.tar.enc" -out "$tmp/pack.tar" 2>/dev/null \
     && tar -xf "$tmp/pack.tar" -C "$tmp"; then
    cp -rn "$tmp/pack/thumbs/." "$OUT/thumbs/" 2>/dev/null
    cp -rn "$tmp/pack/sold/." "$OUT/sold/" 2>/dev/null
    rows=0
    if [[ -f $tmp/pack/meta.jsonl ]]; then
      cat "$tmp/pack/meta.jsonl" >> "$OUT/meta.jsonl"
      rows=$(wc -l < "$tmp/pack/meta.jsonl")
    fi
    echo "$rid" >> "$LEDGER"
    log "run $rid: $rows rows"
    got=$((got + 1))
  else
    log "run $rid: pull FAILED"
  fi
  rm -rf "$tmp"                              # this script's own scratch dir
done
(( got )) && log "pulled $got packs; $(ls "$OUT/thumbs" | wc -l) thumbnails, $(ls "$OUT/sold" | wc -l) sold listings on disk"
exit 0
