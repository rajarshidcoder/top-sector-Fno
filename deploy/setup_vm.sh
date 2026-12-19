#!/usr/bin/env bash
# Runs on the VM after every deploy. Safe to run repeatedly.
# Installs dependencies and the cron job whose schedule is CRON_SCHEDULE in .env.
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$APP_DIR"
TAG="# top-sector-fno"

if ! command -v crontab >/dev/null; then
  sudo apt-get update -qq
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq cron
fi
sudo systemctl enable --now cron

[ -x .venv/bin/python ] || python3 -m venv .venv
.venv/bin/pip install --quiet --disable-pip-version-check -r requirements.txt
chmod +x deploy/*.sh

# Read CRON_SCHEDULE from .env without sourcing it (values may hold special characters).
SCHEDULE="$(sed -n 's/^CRON_SCHEDULE=//p' .env | tail -n1 | tr -d '\r"'\''' | xargs)"
FIELD='[0-9A-Za-z*,/-]+'

# Replace only our own line and keep any other cron jobs.
current="$(crontab -l 2>/dev/null || true)"
others="$(printf '%s\n' "$current" | grep -vF "$TAG" | sed '/^$/d' || true)"

if [ -z "$SCHEDULE" ]; then
  echo "CRON_SCHEDULE is empty: cron job removed (picker will not run automatically)."
  printf '%s\n' "$others" | sed '/^$/d' | crontab -
elif [[ "$SCHEDULE" =~ ^$FIELD( $FIELD){4}$ ]]; then
  { printf '%s\n' "$others" | sed '/^$/d'
    echo "$SCHEDULE $APP_DIR/deploy/run.sh $TAG"; } | crontab -
else
  echo "Invalid CRON_SCHEDULE '$SCHEDULE' (need 5 fields, e.g. '30 4 * * 1-5')." >&2
  exit 1
fi

echo "VM time: $(date -u '+%F %T') UTC"
echo "Installed cron jobs:"
crontab -l
