"""Sellers API: which marketplaces a region's refresh token can actually sell in."""

from __future__ import annotations

from ..config import marketplaces as M
from .sp_api_client import SpApiClient


def participations(client: SpApiClient) -> dict[str, dict]:
    """marketplace code -> participation info, for real Amazon storefronts only.

    The raw list also holds pseudo-marketplaces ("Non-Amazon US", "Amazon Pay", "Invoicing
    Shadow Marketplace", measured 2026-11-18); they are not in the registry and are dropped.
    `hasSuspendedListings` is a listing flag, not a lost authorisation, so it is reported but
    the marketplace still counts as accessible."""
    body = client.request("GET", "/sellers/v1/marketplaceParticipations",
                          throttle_floor=60.0)
    out = {}
    for item in body.get("payload") or []:
        market = M.BY_ID.get((item.get("marketplace") or {}).get("id", ""))
        if market is None:
            continue
        part = item.get("participation") or {}
        out[market.code] = {
            "participating": bool(part.get("isParticipating")),
            "suspended_listings": bool(part.get("hasSuspendedListings")),
            "name": (item.get("marketplace") or {}).get("name", ""),
        }
    return out
