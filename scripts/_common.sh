# shellcheck shell=bash
# Shared runner for every run_*.sh in the project root. Each wrapper sources this file and calls
#     run_job <cli arguments...>
#
# Cron gives a job almost nothing: no PATH to speak of, no locale, a working directory that is
# not the project's. Every step below exists so a run that works by hand also works from cron.
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
PROJECT_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd -P)"
LOG_DIR="${AMAZON_SALES_TRAFFIC_LOG_DIR:-$PROJECT_DIR/logs}"
LOCK_FILE="$LOG_DIR/.amazon_sales_traffic.lock"
ENV_FILE="${AMAZON_SALES_TRAFFIC_ENV_FILE:-$PROJECT_DIR/.env}"

find_uv() {
  local candidate
  for candidate in "${UV_BIN:-}" "$(command -v uv 2>/dev/null || true)" \
                   "$HOME/.local/bin/uv" "$HOME/.cargo/bin/uv" /usr/local/bin/uv /usr/bin/uv; do
    if [[ -n "$candidate" && -x "$candidate" ]]; then
      echo "$candidate"
      return 0
    fi
  done
  return 1
}

run_job() {
  cd "$PROJECT_DIR"
  mkdir -p "$LOG_DIR"
  chmod 700 "$LOG_DIR" 2>/dev/null || true

  # Product titles and brand names carry non-ASCII; under cron's C locale one log line can
  # raise UnicodeEncodeError half way through a healthy run.
  export LANG="${LANG:-C.UTF-8}" LC_ALL="${LC_ALL:-C.UTF-8}" PYTHONIOENCODING="${PYTHONIOENCODING:-utf-8}"
  export PYTHONUNBUFFERED=1
  export AMAZON_SALES_TRAFFIC_LOG_DIR="$LOG_DIR"

  if [[ ! -f "$ENV_FILE" ]]; then
    echo "$(date -Is) CONFIG ERROR: $ENV_FILE not found - copy .env.example to .env" >&2
    exit 2
  fi
  # The file holds live refresh tokens and a database password.
  if [[ "$(stat -c '%a' "$ENV_FILE" 2>/dev/null || echo 600)" != "600" ]]; then
    chmod 600 "$ENV_FILE" 2>/dev/null || echo "$(date -Is) WARNING: chmod 600 $ENV_FILE failed" >&2
  fi

  # One run at a time, whatever the mode: a historical backfill and the daily sync would
  # spend the same per-region report quota and write the same days.
  if command -v flock >/dev/null 2>&1; then
    exec 9>"$LOCK_FILE"
    if ! flock -n 9; then
      echo "$(date -Is) another amazon_sales_traffic run is still in progress; skipping" \
        | tee -a "$LOG_DIR/cron.log" >&2
      exit 0
    fi
  else
    echo "$(date -Is) WARNING: flock not installed - no overlap protection" >&2
  fi

  local uv
  if ! uv="$(find_uv)"; then
    echo "$(date -Is) CONFIG ERROR: uv not found (install: curl -LsSf https://astral.sh/uv/install.sh | sh)" >&2
    exit 2
  fi

  # Under cron (no terminal) everything the process prints goes to logs/cron.log: only
  # warnings and errors, because the full run log is logs/amazon_sales_traffic_YYYYMMDD.log.
  if [[ ! -t 2 ]]; then
    exec >>"$LOG_DIR/cron.log" 2>&1
    echo "── $(date -Is) start: $* ──"
  fi

  # exec: the Python process replaces this shell, so SIGTERM/SIGINT from cron or systemd reach
  # it directly (it finishes the current step and keeps progress) and its exit status is ours.
  # The flock descriptor (9) is inherited, so the lock lives exactly as long as the job.
  exec "$uv" run --project "$PROJECT_DIR" --frozen --quiet \
    python -m amazon_sales_traffic.cli --env-file "$ENV_FILE" "$@"
}
