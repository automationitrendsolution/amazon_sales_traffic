#!/usr/bin/env bash
# Backfill everything Amazon still has (two years back from yesterday - older days cannot be
# fetched). Days already loaded are skipped and reports already requested are reused, so an
# interrupted or quota-limited backfill simply continues next time. Rows are upserted, never
# duplicated. Each run stops requesting after AMAZON_SALES_TRAFFIC_BACKFILL_MINUTES (default 600)
# so a backfill never runs into the weekly sync; the remaining days are fetched by the next run.
# Extra arguments pass through:
#   ./run_historical_sync.sh --year 2025                 one calendar year
#   ./run_historical_sync.sh --year 2024-2026            several years (clamped to 2 years)
#   ./run_historical_sync.sh --start-date 2025-01-01 --end-date 2025-06-30
#   ./run_historical_sync.sh --marketplace UK
source "$(dirname -- "${BASH_SOURCE[0]}")/scripts/_common.sh"
run_job --historical --resume --max-minutes "${AMAZON_SALES_TRAFFIC_BACKFILL_MINUTES:-600}" "$@"
