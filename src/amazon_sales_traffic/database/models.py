"""The one table this job writes: `amazon_sales_traffic`. CREATE TABLE IF NOT EXISTS only.

Grain: one row per marketplace, report day, ASIN granularity and product - the product being
identified by ``row_key``:

    CHILD granularity (default)  row_key = Child_ASIN
    SKU granularity              row_key = Child_ASIN|SKU
    PARENT granularity           row_key = Parent_ASIN

Neither SKU nor ASIN is globally unique (the same ASIN sells in every marketplace; one ASIN can
carry several SKUs), so marketplace and day are always part of the key. Parent_ASIN is NOT part
of the CHILD key: Amazon re-parents variations, and keying on the parent would leave a second,
stale row for the same child-day after a re-fetch.

The field mapping lives in the table itself: every metric column's COMMENT is the Amazon field
it holds (e.g. ``trafficByAsin.sessionsB2B``). Columns added for new Amazon metrics get the same
comment, so the mapping is rebuilt from information_schema on every run - no mapping table.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..config import field_mappings as F
from ..parsers import normalizer as N

TABLE_OPTIONS = "ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci"
SECTION = "asin"

# Structural (non-metric) columns.
FACT_FIXED = ("id", "marketplace", "marketplace_id", "brandname", "Date", "Parent_ASIN",
              "Child_ASIN", "SKU", "asin_granularity", "row_key", "currency_code", "extra_json",
              "report_id", "created_at", "updated_at")


@dataclass
class Mapping:
    """One Amazon field -> column decision (in memory; persisted as the column COMMENT)."""
    section: str
    source_field: str
    normalized_column: str | None
    display_name: str
    category: str
    segment: str
    data_type: str | None
    status: str                    # active | pending_review | observing
    mapping_source: str            # builtin | auto | manual
    marketplace: str | None = None
    notes: str = ""
    marketplaces_seen: set[str] = field(default_factory=set)

    @property
    def key(self) -> tuple[str, str]:
        return self.section, self.source_field


def mapping_for(source_field: str, data_type: str | None, status: str, source: str,
                column: str | None = None) -> Mapping:
    return Mapping(section=SECTION, source_field=source_field,
                   normalized_column=column or N.column_name(source_field),
                   display_name=N.display_name(source_field),
                   category=N.category(source_field), segment=N.segment(source_field),
                   data_type=data_type, status=status, mapping_source=source)


def builtin_mappings() -> list[Mapping]:
    return [mapping_for(path, data_type, "active", "builtin")
            for path, data_type in F.BUILTIN_FIELDS[SECTION].items()]


FIXED_DEFINITIONS = {
    "id": "BIGINT UNSIGNED NOT NULL AUTO_INCREMENT",
    "marketplace": "VARCHAR(8) NOT NULL COMMENT 'US, UK, DE, ... (config/marketplaces.py)'",
    "brandname": "VARCHAR(255) NULL COMMENT 'Catalog Items API brand; NULL = unknown'",
    "Date": "DATE NOT NULL COMMENT 'report day, marketplace calendar'",
    "Parent_ASIN": "VARCHAR(20) NULL",
    "Child_ASIN": "VARCHAR(20) NULL",
    "SKU": "VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NULL "
           "COMMENT 'only filled at SKU granularity'",
    "currency_code": "CHAR(3) NULL",
    "marketplace_id": "VARCHAR(20) NOT NULL",
    "asin_granularity": "VARCHAR(8) NOT NULL DEFAULT 'CHILD'",
    "row_key": "VARCHAR(300) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL "
               "COMMENT 'CHILD: Child_ASIN, SKU: Child_ASIN|SKU, PARENT: Parent_ASIN'",
    "extra_json": "JSON NULL COMMENT 'reported fields without an approved column, and values "
                  "that did not fit their column'",
    "report_id": "VARCHAR(32) NULL",
    "created_at": "TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP",
    "updated_at": "TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP",
}


def desired_order(existing: list[str]) -> list[str]:
    """business_reports-like order for the columns a table has (or will have).

    head (marketplace, brandname, Date, ASINs, SKU) -> the 18 business_reports metrics in their
    order -> the other built-in metrics -> metrics added later (in the order they were added)
    -> technical columns -> id."""
    head = [c for c in F.HEAD_COLUMNS if c in existing]
    known = [c for c in F.LEGACY_ORDER + F.EXTRA_ORDER if c in existing]
    tail = [c for c in F.TAIL_COLUMNS if c in existing]
    placed = set(head) | set(known) | set(tail)
    later = [c for c in existing if c not in placed]
    return head + known + later + tail


def facts_ddl(table: str) -> str:
    sources = {m.normalized_column: m for m in builtin_mappings()}
    order = desired_order(list(F.HEAD_COLUMNS) + list(F.LEGACY_ORDER) + list(F.EXTRA_ORDER)
                          + list(F.TAIL_COLUMNS))
    cols = []
    for name in order:
        if name in FIXED_DEFINITIONS:
            cols.append(f"  `{name}` {FIXED_DEFINITIONS[name]}")
        else:
            m = sources[name]
            cols.append(f"  `{name}` {F.SQL_TYPES[m.data_type]} NULL COMMENT '{m.source_field}'")
    cols += [
        "  PRIMARY KEY (`id`)",
        "  UNIQUE KEY `uq_market_day_product` (`marketplace`, `Date`, `asin_granularity`, `row_key`)",
        "  KEY `idx_date` (`Date`)",
        "  KEY `idx_child_date` (`Child_ASIN`, `Date`)",
        "  KEY `idx_parent_date` (`Parent_ASIN`, `Date`)",
        "  KEY `idx_sku` (`SKU`)",
        "  KEY `idx_brand_date` (`brandname`, `Date`)",
        "  KEY `idx_market_brand_date` (`marketplace`, `brandname`, `Date`)",
    ]
    return (f"CREATE TABLE IF NOT EXISTS `{table}` (\n" + ",\n".join(cols) + f"\n) {TABLE_OPTIONS}"
            "\n  COMMENT='SP-API GET_SALES_AND_TRAFFIC_REPORT by ASIN, one row per marketplace/day/"
            "product'")


def all_ddl(tables: dict[str, str]) -> dict[str, str]:
    return {"facts": facts_ddl(tables["facts"])}
