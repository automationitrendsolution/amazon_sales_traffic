#!/usr/bin/env bash
# Daily cron: the latest days for every accessible marketplace, re-fetching the lookback window
# (AMAZON_SALES_TRAFFIC_LOOKBACK_DAYS) so Amazon's late revisions are picked up.
# Extra arguments pass through, e.g. --marketplace US or --dry-run.
source "$(dirname -- "${BASH_SOURCE[0]}")/scripts/_common.sh"
run_job --sync "$@"
