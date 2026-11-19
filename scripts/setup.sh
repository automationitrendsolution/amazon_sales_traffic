#!/usr/bin/env bash
# One-time / after-every-git-pull setup on a cron host.
#
#   scripts/setup.sh                 uv, .venv, .env permissions, checks, tables
#   scripts/setup.sh --print-cron    also print the recommended crontab block
#   scripts/setup.sh --install-cron  also install it (replaces only its own marked block;
#                                    the previous crontab is backed up first)
set -Eeuo pipefail
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
PROJECT_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd -P)"
source "$SCRIPT_DIR/_common.sh"
cd "$PROJECT_DIR"

action="${1:-}"
step() { printf '\n\033[1m▸ %s\033[0m\n' "$*"; }

step "uv"
if ! uv="$(find_uv)"; then
  echo "installing uv into ~/.local/bin"
  curl -LsSf https://astral.sh/uv/install.sh | sh
  uv="$(find_uv)"
fi
"$uv" --version

step "dependencies (.venv from uv.lock)"
"$uv" sync --frozen

step "directories and permissions"
mkdir -p "$PROJECT_DIR/logs" && chmod 700 "$PROJECT_DIR/logs"
chmod +x "$SCRIPT_DIR"/*.sh "$PROJECT_DIR"/run_*.sh
if [[ ! -f "$ENV_FILE" ]]; then
  cp "$PROJECT_DIR/.env.example" "$ENV_FILE"
  echo "created $ENV_FILE from .env.example - fill it in and run this script again"
fi
chmod 600 "$ENV_FILE"
ls -l "$ENV_FILE"

step "configuration, Amazon login, database"
if ! "$uv" run --frozen python -m amazon_sales_traffic.cli --env-file "$ENV_FILE" --check; then
  echo "fix the failed checks above, then run scripts/setup.sh again" >&2
  exit 2
fi

step "tables"
"$uv" run --frozen python -m amazon_sales_traffic.cli --env-file "$ENV_FILE" --migrate --no-animation

cron_block() {
  cat <<CRON
# >>> amazon_sales_traffic (managed by scripts/setup.sh) >>>
# Times are host-local. Amazon's US day closes at 13:30 IST (midnight Pacific).
# Weekly sync, every Sunday: last 7 days re-fetched and upserted (insert new, update existing):
30 15 * * 0 $PROJECT_DIR/run_weekly_sync.sh
# Nightly backfill slice, at most 10 h: fills every day of the last two years not yet loaded
# (including each new yesterday). Takes a few nights the first time, then only the new day:
30 2 * * * $PROJECT_DIR/run_historical_sync.sh
# Daily health check - the nightly backfill writes each new day (exit 1 = stale; cron alerts on output):
30 17 * * * $PROJECT_DIR/scripts/health_check.sh >/dev/null || echo "amazon_sales_traffic data is stale"
# <<< amazon_sales_traffic <<<
CRON
}

case "$action" in
  --print-cron)
    step "recommended crontab"
    cron_block ;;
  --install-cron)
    step "installing crontab block"
    backup="$PROJECT_DIR/logs/crontab.backup.$(date +%Y%m%d%H%M%S)"
    crontab -l 2>/dev/null > "$backup" || true
    { sed '/# >>> amazon_sales_traffic/,/# <<< amazon_sales_traffic/d' "$backup"; cron_block; } | crontab -
    echo "installed (previous crontab saved to $backup)"
    crontab -l | sed -n '/# >>> amazon_sales_traffic/,/# <<< amazon_sales_traffic/p' ;;
  "") ;;
  *) echo "unknown option $action (use --print-cron or --install-cron)" >&2; exit 2 ;;
esac

step "done"
echo "First full backfill (hours - rate limited by Amazon, safe to interrupt and rerun):"
echo "  $PROJECT_DIR/run_historical_sync.sh"
