#!/usr/bin/env bash
# Run the Sales & Traffic CLI with any arguments, safely from cron or by hand:
#   scripts/run_sales_traffic.sh --sync --marketplace US,UK
#   scripts/run_sales_traffic.sh --start-date 2026-10-01 --end-date 2026-10-31
#   scripts/run_sales_traffic.sh --inspect-fields --marketplace DE
source "$(dirname -- "${BASH_SOURCE[0]}")/_common.sh"
run_job "$@"
