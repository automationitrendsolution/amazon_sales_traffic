"""Catalog Items API 2022-04-01: the brand Amazon shows on each listing, per marketplace.

`searchCatalogItems` takes up to 20 ASINs per call (identifiersType=ASIN) and is limited to
2 requests/second; `includedData=summaries` carries `brand`, `relationships` the parent ASIN.
Measured 2026-11-18 on amazon.co.uk: B0D97RGB59 -> brand "EcoNour", parent B0GQNDYP1N.
"""

from __future__ import annotations

from .sp_api_client import SpApiClient

MAX_IDENTIFIERS = 20


def brands(client: SpApiClient, marketplace_id: str, asins: list[str]) -> dict[str, dict]:
    """asin -> {"brand": str|None, "parent": str|None} for the ASINs Amazon returned.

    ASINs Amazon does not return (suppressed or deleted listings) are simply absent."""
    if not asins:
        return {}
    if len(asins) > MAX_IDENTIFIERS:
        raise ValueError(f"at most {MAX_IDENTIFIERS} ASINs per call")
    body = client.request("GET", "/catalog/2022-04-01/items", params={
        "identifiers": ",".join(asins),
        "identifiersType": "ASIN",
        "marketplaceIds": marketplace_id,
        "includedData": "summaries,relationships",
        "pageSize": MAX_IDENTIFIERS,
    })
    out = {}
    for item in body.get("items") or []:
        asin = item.get("asin")
        if not asin:
            continue
        brand = None
        for summary in item.get("summaries") or []:
            if summary.get("marketplaceId") in (None, marketplace_id) and summary.get("brand"):
                brand = str(summary["brand"]).strip()[:255] or None
                break
        parent = None
        for rel_block in item.get("relationships") or []:
            if rel_block.get("marketplaceId") not in (None, marketplace_id):
                continue
            for rel in rel_block.get("relationships") or []:
                parents = rel.get("parentAsins") or []
                if parents:
                    parent = parents[0]
                    break
        out[asin] = {"brand": brand, "parent": parent}
    return out
