#!/usr/bin/env bash
# Weekly cron (Sunday): re-fetch the last 7 days (env AMAZON_SALES_TRAFFIC_WEEKLY_DAYS) for every
# accessible marketplace and upsert them - new rows are inserted, existing rows updated in place
# (unique key marketplace + Date + asin_granularity + row_key), so nothing is ever duplicated.
# Extra arguments pass through, e.g. --marketplace US,UK or --dry-run.
source "$(dirname -- "${BASH_SOURCE[0]}")/scripts/_common.sh"
run_job --sync --days "${AMAZON_SALES_TRAFFIC_WEEKLY_DAYS:-7}" "$@"
