#!/usr/bin/env bash
# One command on the server: text prompt -> TTM video.
#
#   bash scripts/ttm/shot.sh <scene> "<prompt>" [extra run_video_shot.py flags]
#   bash scripts/ttm/shot.sh the-pianist "Slowly orbit the pianist to his right, then settle on a close frame." --auto-lens
#
# - shot name: SHOT env var, else p-MMDD-HHMMSS (unique, so nothing is ever overwritten)
# - runs in the background (the TTM step takes about 70 min) and logs to logs/<scene>-<shot>.log;
#   set FOREGROUND=1 to stay attached
# - prompt "-" reuses an existing shot (needs SHOT=<name>); with --resume it continues after --skip-ttm:
#     SHOT=p-1025-214358 bash scripts/ttm/shot.sh the-pianist - --resume
# - extra flags go to run_video_shot.py: --auto-lens, --skip-ttm, --dry-run, --start S, --extra-prompt "...", ...
# See scripts/ttm/README.md. Run from anywhere; the repo root is derived from this file's location.
set -euo pipefail

if [ "$#" -lt 2 ]; then
  sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'
  exit 2
fi
scene="$1"; prompt="$2"; shift 2
if [ -z "${prompt// /}" ]; then
  echo "shot.sh: the prompt is empty. Pass a sentence in quotes, or '-' to reuse an existing shot." >&2
  echo "         (an empty \$P / \$PROMPT variable in the shell is the usual cause)" >&2
  exit 2
fi

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
shot="${SHOT:-p-$(date +%m%d-%H%M%S)}"
mkdir -p "$repo/logs"
log="$repo/logs/${scene}-${shot}.log"
cd "$repo"

command=(python3 scripts/ttm/run_video_shot.py --scene "$scene" --shot "$shot")
if [ "$prompt" != "-" ]; then command+=(--prompt "$prompt"); fi
command+=("$@")

if [ "${FOREGROUND:-0}" = "1" ]; then
  # No `exec` here: inside a pipeline it only replaces a subshell, the script then fell through to the background
  # launch below and every foreground run started a second, identical run (overwriting its log and run.json).
  "${command[@]}" 2>&1 | tee "$log"
  exit "${PIPESTATUS[0]}"
fi
nohup "${command[@]}" > "$log" 2>&1 &
echo "started: scene=$scene shot=$shot pid=$!"
echo "follow:  tail -f $log"
echo "result:  video/$scene/shots/$shot/run.json  (written when it finishes)"
