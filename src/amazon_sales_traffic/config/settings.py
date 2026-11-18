"""Settings from `.env` next to the project, validated once at startup.

Variable names follow the iTrend-Cron-Scripts Amazon jobs (amazon_fba_inventory etc.), so one
set of credentials works for all of them; the names other SP-API tools use are accepted too.
Values already in the real environment win over `.env`, so a managed host can inject secrets
without editing files. Nothing here is ever printed unmasked.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import marketplaces as M

PROJECT_DIR = Path(__file__).resolve().parents[3]
DEFAULT_ENV_FILE = PROJECT_DIR / ".env"
LWA_TOKEN_URL = "https://api.amazon.com/auth/o2/token"
REPORT_TYPE = "GET_SALES_AND_TRAFFIC_REPORT"

# Amazon cancels a Sales & Traffic report whose start date is more than two years ago
# (sellerSalesAndTrafficReport.json, dataStartTime). 730 days stays inside that.
MAX_HISTORY_DAYS = 730

CLIENT_ID_KEYS = ("SP_API_LWA_CLIENT_ID", "SP_API_CLIENT_ID", "AMAZON_SP_API_CLIENT_ID",
                  "LWA_APP_ID", "LWA_CLIENT_ID", "AMAZON_LWA_CLIENT_ID")
CLIENT_SECRET_KEYS = ("SP_API_LWA_CLIENT_SECRET", "SP_API_CLIENT_SECRET",
                      "AMAZON_SP_API_CLIENT_SECRET", "LWA_CLIENT_SECRET", "AMAZON_LWA_CLIENT_SECRET")
REFRESH_TOKEN_KEYS = ("SP_API_REFRESH_TOKEN", "AMAZON_SP_API_REFRESH_TOKEN", "LWA_REFRESH_TOKEN")
DB_KEYS = {
    "host": ("WAREHOUSE_DB_HOST", "AMAZON_DB_HOST"),
    "port": ("WAREHOUSE_DB_PORT", "AMAZON_DB_PORT"),
    "name": ("WAREHOUSE_DB_NAME", "AMAZON_DB_NAME"),
    "user": ("WAREHOUSE_USER", "WAREHOUSE_WRITER_USER", "WAREHOUSE_DB_USER", "AMAZON_DB_USER"),
    "password": ("WAREHOUSE_PASSWORD", "WAREHOUSE_WRITER_PASSWORD", "WAREHOUSE_DB_PASSWORD",
                 "AMAZON_DB_PASSWORD"),
}
_TABLE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
GRANULARITIES = ("CHILD", "SKU", "PARENT")


class ConfigError(Exception):
    """A setting is missing or malformed: exit status 2, nothing is fetched or written."""


def load_env(path: str | Path) -> bool:
    """Read KEY=value lines into os.environ (existing variables win). Returns False if absent."""
    path = Path(path)
    if not path.is_file():
        return False
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line.startswith("export "):
            line = line[7:].strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if value[:1] in ("'", '"') and value[-1:] == value[:1] and len(value) > 1:
            value = value[1:-1]
        else:
            value = value.split(" #")[0].strip()
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) and key not in os.environ:
            os.environ[key] = value
    return True


def env(*names: str, default: str = "") -> str:
    for name in names:
        value = os.environ.get(name)
        if value is not None and value.strip():
            return value.strip()
    return default


def _int(name: str, default: int, lo: int, hi: int) -> int:
    raw = env(name, default=str(default))
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name}={raw!r} must be a whole number") from None
    if not lo <= value <= hi:
        raise ConfigError(f"{name}={value} must be between {lo} and {hi}")
    return value


def _bool(name: str, default: bool) -> bool:
    raw = env(name, default="true" if default else "false").lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{name}={raw!r} must be true or false")


@dataclass
class Settings:
    client_id: str
    client_secret: str = field(repr=False)
    # region -> refresh token, and marketplace code -> its own token where one is set
    region_tokens: dict[str, str] = field(repr=False, default_factory=dict)
    market_tokens: dict[str, str] = field(repr=False, default_factory=dict)
    requested_markets: tuple[str, ...] = ()   # codes; empty = every marketplace ("ALL")
    db_host: str = ""
    db_port: int = 3306
    db_name: str = ""
    db_user: str = ""
    db_password: str = field(repr=False, default="")
    table: str = "amazon_sales_traffic"
    lookback_days: int = 14
    historical_days: int = MAX_HISTORY_DAYS
    batch_size: int = 500
    retry_count: int = 8
    poll_seconds: int = 20
    report_timeout_minutes: int = 30
    report_reuse_hours: int = 12
    reports_in_flight: int = 5
    asin_granularity: str = "CHILD"
    auto_approve_fields: bool = True
    brand_lookup: bool = True
    log_level: str = "INFO"
    log_retention_days: int = 30
    log_dir: Path = PROJECT_DIR / "logs"

    # ── derived ─────────────────────────────────────────────────────────────
    @property
    def tables(self) -> dict[str, str]:
        """The one table this job owns. Nothing else is ever created or altered."""
        return {"facts": self.table}

    @property
    def state_file(self) -> Path:
        """Days Amazon had no data for (no rows to remember them by), so backfills skip them."""
        return self.log_dir / "no_data_days.json"

    def token_for(self, market: M.Marketplace) -> str:
        return self.market_tokens.get(market.code) or self.region_tokens.get(market.region, "")

    def token_key_for(self, market: M.Marketplace) -> str:
        if self.market_tokens.get(market.code):
            return f"SP_API_REFRESH_TOKEN_{market.code}"
        return f"SP_API_REFRESH_TOKEN_{market.region.upper()}"

    @property
    def secrets(self) -> tuple[str, ...]:
        values = [self.client_secret, self.db_password, *self.region_tokens.values(),
                  *self.market_tokens.values()]
        return tuple(v for v in values if v and len(v) >= 6)

    def describe(self) -> list[tuple[str, str]]:
        def masked(v: str) -> str:
            return f"set ({len(v)} chars)" if v else "not set"
        markets = ", ".join(self.requested_markets) or "ALL"
        rows = [
            ("Marketplaces", markets),
            ("LWA client ID", (self.client_id[:30] + "…") if self.client_id else "MISSING"),
            ("LWA client secret", masked(self.client_secret)),
        ]
        rows += [(f"Refresh token {r.upper()}", masked(self.region_tokens.get(r, "")))
                 for r in M.REGION_HOSTS]
        rows += [(f"Refresh token {c}", masked(t)) for c, t in sorted(self.market_tokens.items())]
        rows += [
            ("Database", f"{self.db_user}@{self.db_host}:{self.db_port}/{self.db_name}"),
            ("Table", self.table),
            ("Granularity", self.asin_granularity),
            ("Lookback days", str(self.lookback_days)),
        ]
        return rows


def from_env(need_api: bool = True, need_db: bool = True) -> Settings:
    missing: list[str] = []
    client_id = env(*CLIENT_ID_KEYS)
    client_secret = env(*CLIENT_SECRET_KEYS)
    if need_api:
        if not client_id:
            missing.append(CLIENT_ID_KEYS[0])
        if not client_secret:
            missing.append(CLIENT_SECRET_KEYS[0])

    # Refresh tokens: SP_API_REFRESH_TOKEN_<REGION>, plus the plain SP_API_REFRESH_TOKEN for the
    # SP_API_REGION region (default na) - the layout amazon_fba_inventory/.env already uses.
    plain_region = env("SP_API_REGION", default="na").lower()
    plain_region = {"us-east-1": "na", "eu-west-1": "eu", "us-west-2": "fe"}.get(plain_region,
                                                                                 plain_region)
    if plain_region not in M.REGION_HOSTS:
        raise ConfigError(f"SP_API_REGION={plain_region!r} must be one of "
                          f"{', '.join(M.REGION_HOSTS)}")
    region_tokens = {}
    for region in M.REGION_HOSTS:
        token = env(f"SP_API_REFRESH_TOKEN_{region.upper()}")
        if not token and region == plain_region:
            token = env(*REFRESH_TOKEN_KEYS)
        if token:
            region_tokens[region] = token
    market_tokens = {}
    for m in M.all_marketplaces():
        keys = [f"SP_API_REFRESH_TOKEN_{m.code}"] + (["SP_API_REFRESH_TOKEN_GB"] if m.code == "UK"
                                                      else [])
        token = env(*keys)
        if token:
            market_tokens[m.code] = token
    if need_api and not region_tokens and not market_tokens:
        missing.append("SP_API_REFRESH_TOKEN_NA (or _EU / _FE)")

    db = {k: env(*names) for k, names in DB_KEYS.items()}
    if need_db:
        missing += [DB_KEYS[k][0] for k in ("host", "name", "user") if not db[k]]
    if missing:
        raise ConfigError("missing in .env: " + ", ".join(missing))

    raw_markets = env("AMAZON_MARKETPLACES", "AMAZON_SALES_TRAFFIC_MARKETPLACES", default="ALL")
    requested = parse_marketplaces(raw_markets, "AMAZON_MARKETPLACES")

    try:
        port = int(db["port"] or 3306)
    except ValueError:
        raise ConfigError("WAREHOUSE_DB_PORT must be a number") from None

    table = env("AMAZON_SALES_TRAFFIC_TABLE", default="amazon_sales_traffic")
    if not _TABLE_RE.fullmatch(table):
        raise ConfigError(f"AMAZON_SALES_TRAFFIC_TABLE={table!r}: letters, digits and _ only, "
                          f"at most 64 characters")
    granularity = env("AMAZON_SALES_TRAFFIC_ASIN_GRANULARITY", default="CHILD").upper()
    if granularity not in GRANULARITIES:
        raise ConfigError(f"AMAZON_SALES_TRAFFIC_ASIN_GRANULARITY must be one of "
                          f"{', '.join(GRANULARITIES)}")
    level = env("AMAZON_SALES_TRAFFIC_LOG_LEVEL", default="INFO").upper()
    if level not in ("DEBUG", "INFO", "WARNING", "ERROR"):
        raise ConfigError("AMAZON_SALES_TRAFFIC_LOG_LEVEL must be DEBUG, INFO, WARNING or ERROR")
    log_dir = Path(env("AMAZON_SALES_TRAFFIC_LOG_DIR", default=str(PROJECT_DIR / "logs")))

    return Settings(
        client_id=client_id, client_secret=client_secret,
        region_tokens=region_tokens, market_tokens=market_tokens,
        requested_markets=requested,
        db_host=db["host"], db_port=port, db_name=db["name"], db_user=db["user"],
        db_password=db["password"], table=table,
        lookback_days=_int("AMAZON_SALES_TRAFFIC_LOOKBACK_DAYS", 14, 1, 90),
        historical_days=_int("AMAZON_SALES_TRAFFIC_HISTORICAL_DAYS", MAX_HISTORY_DAYS, 1,
                             MAX_HISTORY_DAYS),
        batch_size=_int("AMAZON_SALES_TRAFFIC_BATCH_SIZE", 500, 1, 5000),
        retry_count=_int("AMAZON_SALES_TRAFFIC_RETRY_COUNT", 8, 1, 30),
        poll_seconds=_int("AMAZON_SALES_TRAFFIC_POLL_SECONDS", 20, 5, 600),
        report_timeout_minutes=_int("AMAZON_SALES_TRAFFIC_REPORT_TIMEOUT_MINUTES", 30, 2, 240),
        report_reuse_hours=_int("AMAZON_SALES_TRAFFIC_FRESH_HOURS", 12, 0, 72),
        reports_in_flight=_int("AMAZON_SALES_TRAFFIC_REPORTS_IN_FLIGHT", 5, 1, 15),
        asin_granularity=granularity,
        auto_approve_fields=_bool("AMAZON_SALES_TRAFFIC_AUTO_APPROVE_FIELDS", True),
        brand_lookup=_bool("AMAZON_SALES_TRAFFIC_BRAND_LOOKUP", True),
        log_level=level,
        log_retention_days=_int("AMAZON_SALES_TRAFFIC_LOG_RETENTION_DAYS", 30, 1, 3650),
        log_dir=log_dir,
    )


def parse_marketplaces(raw: str, source: str = "--marketplace") -> tuple[str, ...]:
    """'US,UK,DE' -> ('US', 'UK', 'DE'); 'ALL' or '' -> () meaning every marketplace."""
    items = [x.strip() for x in raw.split(",") if x.strip()]
    if not items or any(x.upper() == "ALL" for x in items):
        return ()
    codes: list[str] = []
    unknown = []
    for item in items:
        m = M.lookup(item)
        if m is None:
            unknown.append(item)
        elif m.code not in codes:
            codes.append(m.code)
    if unknown:
        raise ConfigError(f"{source}: unknown marketplace {', '.join(unknown)} - use a code "
                          f"({', '.join(sorted(M.BY_CODE))}), ALL, or an Amazon marketplace ID")
    return tuple(codes)


def redact(text: str, secrets: tuple[str, ...]) -> str:
    """Strip any secret an exception message or URL might carry before it is logged."""
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    # LWA tokens that are not in Settings (e.g. a freshly issued access token)
    return re.sub(r"(Atz[ar]\|)[A-Za-z0-9_\-|.=+/]{8,}", r"\1***", text)
