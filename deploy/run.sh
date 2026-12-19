#!/usr/bin/env bash
# Runs the OI sector picker once. Called by cron on the VM.
#   deploy/run.sh              normal run
#   deploy/run.sh --refresh    rebuild sector_fno_stocks.json first
set -uo pipefail
umask 077

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$APP_DIR" || exit 1
mkdir -p logs

# Everything printed from here on goes to one log file per day.
exec >>"logs/$(date -u +%F).log" 2>&1

# Lock: if a run (cron or deploy) is already in progress, skip this one,
# so the Telegram channel never gets the same list twice.
exec 9>logs/.lock
if ! flock -n 9; then
  echo "$(date -u '+%F %T') UTC another run is in progress, skipping"
  exit 0
fi

export PYTHONUNBUFFERED=1 PYTHONIOENCODING=utf-8

echo "===== $(date -u '+%F %T') UTC START"
timeout 15m .venv/bin/python oi_sector_picker.py "$@"
code=$?
echo "===== $(date -u '+%F %T') UTC END (exit $code)"

find logs -name '*.log' -mtime +30 -delete
exit "$code"
