"""brandname for every row, from the SP-API Catalog Items API.

Why the Catalog API and not a local table (inspected 2026-11-18, powerbidb + gen_ai_db):
`product_categorisation*` and `master_asin` carry no brand; `pm_product.brand` is empty for
3,716 of 3,717 products; `asin_brand_name`, `keepa_product_metadata` and
`sales_change_automation_all_asins` are scraped mixes of our and competitor ASINs with no
marketplace. Amazon's own listing data is the authoritative, marketplace-specific source.

Resolution per row: brand of the child ASIN -> brand of the parent ASIN -> NULL (never guessed).

No separate cache table: a brand already stored on any row of `amazon_sales_traffic` for the
same marketplace and child ASIN is reused. Only ASINs never branded before are looked up
(20 per call), so after the first run a daily sync makes few or no catalog calls.
"""

from __future__ import annotations

from ..api import catalog
from ..api.sp_api_client import ApiError, AuthError, SpApiClient
from ..config.marketplaces import Marketplace
from ..config.settings import Settings
from ..database import repository as repo
from ..utils.logger import get_logger
from ..utils.retry import sleep
from ..utils.validators import is_asin

log = get_logger("brand")


class BrandResolver:
    def __init__(self, settings: Settings, client: SpApiClient | None, market: Marketplace,
                 dry_run: bool = False) -> None:
        self.s = settings
        self.client = client
        self.market = market
        self.dry_run = dry_run
        self.enabled = settings.brand_lookup and client is not None
        self.brands: dict[str, str | None] = {}
        self.parents: dict[str, str | None] = {}
        self.calls = 0

    def resolve(self, conn, pairs: list[tuple[str | None, str | None]]) -> None:
        """Make sure every (child, parent) pair can be answered. Looks up only children with no
        known brand - and their parents, the fallback."""
        children = {c for c, _ in pairs if is_asin(c)} - set(self.brands)
        if not children:
            return
        known: dict[str, str] = {}
        if conn is not None:
            try:
                with conn.cursor() as cur:
                    known = repo.known_brands(cur, self.s.tables["facts"], self.market.code,
                                              sorted(children))
                conn.commit()
            except Exception as exc:  # noqa: BLE001 - e.g. the table does not exist yet (dry run)
                log.debug("stored brands unavailable: %s", exc)
        self.brands.update(known)
        unknown = children - set(known)
        parents = {p for c, p in pairs if c in unknown and is_asin(p)}
        todo = sorted((unknown | parents) - set(self.brands))
        if not todo or not self.enabled:
            return
        for start in range(0, len(todo), catalog.MAX_IDENTIFIERS):
            chunk = todo[start:start + catalog.MAX_IDENTIFIERS]
            try:
                result = catalog.brands(self.client, self.market.marketplace_id, chunk)
            except AuthError as exc:
                log.warning("%s brand lookup disabled for this run: %s", self.market.code, exc)
                self.enabled = False
                break
            except ApiError as exc:
                log.warning("%s brand lookup failed for %d ASINs (kept NULL, retried next run): "
                            "%s", self.market.code, len(chunk), exc)
                continue
            self.calls += 1
            for asin in chunk:
                item = result.get(asin) or {}
                self.brands[asin] = item.get("brand") or self.brands.get(asin)
                self.parents[asin] = item.get("parent") or self.parents.get(asin)
            sleep(0.5)                                  # Catalog Items: 2 requests/second
        log.debug("%s brands: %d stored, %d looked up in %d calls", self.market.code, len(known),
                  len(todo), self.calls)

    def brand_for(self, child: str | None, parent: str | None) -> str | None:
        if child and self.brands.get(child):
            return self.brands[child]
        parent = parent or (self.parents.get(child) if child else None)
        if parent and self.brands.get(parent):
            return self.brands[parent]
        return None
