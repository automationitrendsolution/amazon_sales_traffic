#!/usr/bin/env bash
# Backfill up to two years (Amazon's limit). Days already loaded are skipped and reports already
# requested are reused, so an interrupted or quota-limited backfill simply continues next time.
# Each run stops requesting after AMAZON_SALES_TRAFFIC_BACKFILL_MINUTES (default 600) so a
# backfill never runs into the daily sync; the remaining days are fetched by the next run.
# Extra arguments pass through, e.g. --marketplace UK --start-date 2025-01-01.
source "$(dirname -- "${BASH_SOURCE[0]}")/_common.sh"
run_job --historical --resume --max-minutes "${AMAZON_SALES_TRAFFIC_BACKFILL_MINUTES:-600}" "$@"
