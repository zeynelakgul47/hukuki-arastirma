#!/usr/bin/env bash
# Separate worker: it never starts or restarts the MCP service.
# Gap-driven: compares Bedesten's totals with the archive over the last
# MVE_SYNC_MONTHS months and fetches only missing decisions (resumable).
set -euo pipefail

# Leave part of Bedesten's per-IP quota for live MCP searches.
export BEDESTEN_RATE_REFILL_S="${MVE_SYNC_RATE_S:-4.5}"

exec /opt/mve/current/.venv/bin/python -m hukuki_mcp.daily_sync \
  --archive /var/lib/mve/arsiv-index.sqlite \
  --state /var/lib/mve/archive-sync.sqlite \
  --source yargitay \
  --source danistay \
  --source emsal \
  --months "${MVE_SYNC_MONTHS:-36}" \
  --budget-minutes "${MVE_SYNC_BUDGET_MINUTES:-165}" \
  --timeout 120
