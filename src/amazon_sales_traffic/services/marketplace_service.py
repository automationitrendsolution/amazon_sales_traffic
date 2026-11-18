"""Which marketplaces to synchronise: configured, has a token, and actually authorised.

Authorisation is not assumed: each region's token is asked (Sellers API
getMarketplaceParticipations) which storefronts it can sell in. A marketplace with no token for
its region, or not in that list, is skipped with a note - it does not fail the run. If the
Sellers API itself is unavailable (e.g. the app lacks the role), the marketplaces are still
attempted and the report request decides.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..api import sellers
from ..api.sp_api_client import ApiError, AuthError, SpApiClient
from ..config import marketplaces as M
from ..config.settings import Settings
from ..utils.logger import get_logger

log = get_logger("marketplaces")


@dataclass
class Target:
    market: M.Marketplace
    status: str        # ready | unverified | no_token | not_authorized | auth_failed | not_requested
    detail: str = ""

    @property
    def runnable(self) -> bool:
        return self.status in ("ready", "unverified")


def make_client(s: Settings, market: M.Marketplace) -> SpApiClient | None:
    token = s.token_for(market)
    if not token:
        return None
    return SpApiClient(host=market.host, region=market.region, refresh_token=token,
                       token_key=s.token_key_for(market), client_id=s.client_id,
                       client_secret=s.client_secret, retry_count=s.retry_count,
                       secrets=s.secrets)


def resolve(s: Settings, requested: tuple[str, ...] | None = None) -> list[Target]:
    """Targets for every registry marketplace, in registry order.

    `requested` (codes) overrides AMAZON_MARKETPLACES; empty means ALL accessible."""
    requested = s.requested_markets if requested is None else requested
    # One participation lookup per distinct token (a region, or a marketplace's own token).
    participations: dict[str, dict | Exception] = {}
    targets = []
    for market in M.all_marketplaces():
        wanted = not requested or market.code in requested
        token = s.token_for(market)
        if not wanted:
            targets.append(Target(market, "not_requested"))
            continue
        if not token:
            targets.append(Target(market, "no_token",
                                  f"no {market.region.upper()} token ({s.token_key_for(market)})"))
            continue
        key = s.token_key_for(market)
        if key not in participations:
            client = make_client(s, market)
            try:
                participations[key] = sellers.participations(client)
            except (AuthError, ApiError) as exc:
                participations[key] = exc
        result = participations[key]
        if isinstance(result, AuthError):
            targets.append(Target(market, "auth_failed", str(result)))
        elif isinstance(result, Exception):
            targets.append(Target(market, "unverified",
                                  f"participation check failed ({result}); will try the report"))
        elif market.code in result and result[market.code]["participating"]:
            note = " (account has suspended listings)" if result[market.code][
                "suspended_listings"] else ""
            targets.append(Target(market, "ready", f"authorised{note}"))
        else:
            targets.append(Target(market, "not_authorized",
                                  f"{key} is not authorised to sell on {market.domain}"))
    # With ALL, only marketplaces the account can reach are of interest.
    if not requested:
        targets = [t for t in targets if t.status in ("ready", "unverified", "auth_failed")]
    return targets
