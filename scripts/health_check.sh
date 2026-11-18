#!/usr/bin/env bash
# Exit 0 when every configured marketplace has data loaded within the last 36 hours (change with
# --max-age-hours N), 1 otherwise - for monitoring. Writes nothing.
set -Eeuo pipefail
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
PROJECT_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd -P)"
source "$SCRIPT_DIR/_common.sh"
uv="$(find_uv)" || { echo "uv not found" >&2; exit 2; }
cd "$PROJECT_DIR"
export LANG="${LANG:-C.UTF-8}" LC_ALL="${LC_ALL:-C.UTF-8}"
exec "$uv" run --project "$PROJECT_DIR" --frozen --quiet \
  python -m amazon_sales_traffic.cli --env-file "$ENV_FILE" --health "$@"
