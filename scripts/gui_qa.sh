#!/usr/bin/env bash
# Every page, three widths, light and dark, both editions — in resumable shards.
#
#   scripts/gui_qa.sh [edition...]        (default: desktop home)
#
# A single unsharded run of ~440 page loads does not fit one tool timeout, and a sweep
# that is killed proves nothing. Each edition is split into SHARDS browser runs, each
# writing its own JSON; a finished shard is never re-run, so an interrupted sweep resumes
# where it stopped. Shards run one at a time: two headless Chromiums on a 7 GB box is how
# a shard gets OOM-killed halfway and reports nothing. The merge step is the one verdict
# (non-200, console error, privacy leak, overflow, unequal pills).
#
# BANANA_GUI_DB must be a COPY of the database (never the live file):
#   scripts/gui_qa.sh
#   BANANA_QA_SHARDS=8 scripts/gui_qa.sh home
set -u
REPO="$(cd "$(dirname "$0")/.." && pwd)"
PY="$REPO/.venv/bin/python"
SHARDS="${BANANA_QA_SHARDS:-6}"
STATE="${BANANA_QA_STATE:-/root/banana-stand-review/gui-qa/p10/state}"
SHOTS="${BANANA_GUI_SHOTS:-}"
DB="${BANANA_GUI_DB:-}"
KEY="${BANANA_GUI_KEY:-}"
EDITIONS=("$@"); [ ${#EDITIONS[@]} -eq 0 ] && EDITIONS=(desktop home)
mkdir -p "$STATE"

fail=0
for edition in "${EDITIONS[@]}"; do
  files=()
  for i in $(seq 0 $((SHARDS - 1))); do
    out="$STATE/$edition-$i.json"
    files+=("$out")
    if [ -s "$out" ]; then
      echo "== $edition shard $i: already done"
      continue
    fi
    echo "== $edition shard $i/$SHARDS"
    BANANA_GUI_DB="$DB" BANANA_GUI_KEY="$KEY" BANANA_EDITION="$edition" \
      "$PY" "$REPO/tests/gui/sweep.py" --edition "$edition" --shard "$i/$SHARDS" \
      --out "$out" ${SHOTS:+--shots "$SHOTS"} >"$STATE/$edition-$i.log" 2>&1
    rc=$?
    if [ $rc -ne 0 ] || [ ! -s "$out" ]; then
      echo "   shard failed (rc=$rc) — see $STATE/$edition-$i.log"
      fail=1
    fi
  done
  echo "== $edition: merging ${#files[@]} shards"
  joined=$(IFS=,; echo "${files[*]}")
  "$PY" "$REPO/tests/gui/sweep.py" --merge "$joined" \
    --json "$STATE/$edition-summary.json" > "$STATE/$edition-verdict.txt" 2>&1
  rc=$?
  echo "   $edition exit=$rc  (summary: $STATE/$edition-summary.json)"
  [ $rc -ne 0 ] && fail=1
done
exit $fail
