#!/usr/bin/env bash
# Keep bot/live_bot.py alive until the options race deadline, then stop for good.
# Restart order (never co-write state with two bots): kill THIS supervisor first,
# then the bot, ps-check, relaunch.
set -u
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
STATE_DIR="${MERIDIAN_STATE_DIR:-$(dirname "$REPO_DIR")/options-week-state}"
SUPERVISOR_LOG="$STATE_DIR/supervisor.log"
DEADLINE_EPOCH=$(date -u -j -f "%Y-%m-%dT%H:%M:%SZ" "2027-01-04T21:35:00Z" +%s 2>/dev/null \
  || date -u -d "2027-01-04T21:35:00Z" +%s)
export RACE_COMMIT8="${RACE_COMMIT8:-$(git -C "$REPO_DIR" rev-parse HEAD 2>/dev/null | cut -c1-8)}"
export MERIDIAN_STATE_DIR="$STATE_DIR"
if [ -z "${CT_API_KEY:-}" ]; then
  KEYFILE="$REPO_DIR/../../../private/predicted_options_week.txt"
  CT_API_KEY="$(cut -d= -f2 "$KEYFILE" 2>/dev/null)"
  export CT_API_KEY
fi
mkdir -p "$STATE_DIR"
say() { printf '%s supervisor: %s\n' "$(date -u +%FT%TZ)" "$*" | tee -a "$SUPERVISOR_LOG"; }
say "start; commit8=$RACE_COMMIT8 deadline_epoch=$DEADLINE_EPOCH state=$STATE_DIR"
while [ "$(date -u +%s)" -lt "$DEADLINE_EPOCH" ]; do
  python3 "$REPO_DIR/bot/live_bot.py" >>"$STATE_DIR/bot.log" 2>&1
  code=$?
  now="$(date -u +%s)"
  if [ "$now" -ge "$DEADLINE_EPOCH" ]; then
    say "bot exited ($code) after deadline; done"
    break
  fi
  say "bot exited ($code); restarting in 15s"
  sleep 15
done
say "supervisor finished"
