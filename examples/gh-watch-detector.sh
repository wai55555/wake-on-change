#!/usr/bin/env bash
# Muse hook script: poll the detector, wake only on change.
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"
cd "$HOME/workspace/token-watch"
if [ "${HATCH_HOOK_DRY_RUN:-0}" = "1" ]; then
  out="$(python3 detector.py cycle --dry-run)"
else
  out="$(python3 detector.py cycle)"
fi
log "wake-on-change cycle" "$out"
decision="$(printf '%s' "$out" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("decision") or "silent")')"
if [ "${HATCH_HOOK_DRY_RUN:-0}" = "1" ]; then
  # 防御的に dry-run では decision に関係なく wake を呼ばない
  silent "wake-on-change cycle (dry-run)" "$out"
elif [ "$decision" = "wake" ]; then
  wake "change detected" "$out"
else
  silent "wake-on-change cycle" "$out"
fi
