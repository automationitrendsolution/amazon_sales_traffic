"""Verified Amazon field -> database column mappings, and the category rules for new fields.

Only the report's per-ASIN section (``salesAndTrafficByAsin``: one row per child ASIN for the
report day) is stored, in ``amazon_sales_traffic``. The account-total section is not stored.

A field is identified by its path inside the row, e.g. ``trafficByAsin.sessions``.

``LEGACY_ALIASES`` are the column names of the existing ``business_reports`` /
``business_reports_Uk`` tables. They were verified value-for-value against live reports on
2026-11-18 (US 2026-11-12: 1,047 rows, sessions 17,720 both sides; UK 2026-11-16: B0D97RGB59
sessions 20, session % 0.45, page views 26, buy box 100, units 4, unit session % 20, sales 87.82,
order items 4). Keeping these names lets existing queries move to the new table unchanged.

Every other field gets a column name derived mechanically from Amazon's name (see
``parsers.normalizer.column_name``): ``browserSessionsB2B`` -> ``Browser_Sessions__B2B``.

``BUILTIN_FIELDS`` lists the fields of Amazon's published report schema
(selling-partner-api-models/schemas/reports/sellerSalesAndTrafficReport.json). Fields Amazon
sends that the schema does not list - e.g. ``salesByAsin.unitsShipped`` and the
``*B2B`` refund/shipping figures, which live reports already carry - are found and added by the
field-detection engine at run time, exactly as a future new metric would be.
"""

from __future__ import annotations

# Amazon leaf name (without the B2B suffix) -> legacy column name (B2B variant adds "__B2B").
LEGACY_ALIASES = {
    "sessions": "Sessions__Total",
    "sessionPercentage": "Session_Percentage__Total",
    "pageViews": "Page_Views__Total",
    "pageViewsPercentage": "Page_Views_Percentage__Total",
    "buyBoxPercentage": "Featured_Offer_Buy_Box_Percentage",
    "unitsOrdered": "Units_Ordered",
    "unitSessionPercentage": "Unit_Session_Percentage",
    "orderedProductSales": "Ordered_Product_Sales",
    "totalOrderItems": "Total_Order_Items",
}

# Data types a metric column can have. `money` is Amazon's {amount, currencyCode} object; its
# amount is stored, the currency goes to the row's `currency_code` column.
SQL_TYPES = {
    "int": "INT",
    "decimal": "DECIMAL(14,4)",
    "money": "DECIMAL(18,2)",
}
# Largest absolute value each type can hold - anything bigger is kept in extra_json instead of
# making MySQL (strict mode) reject the whole batch.
TYPE_LIMITS = {
    "int": 2_147_483_647,
    "decimal": 9_999_999_999.9999,
    "money": 9_999_999_999_999_999.99,
}

_ASIN_SALES = {
    "unitsOrdered": "int", "unitsOrderedB2B": "int",
    "orderedProductSales": "money", "orderedProductSalesB2B": "money",
    "totalOrderItems": "int", "totalOrderItemsB2B": "int",
}
_ASIN_TRAFFIC = {
    **{f"{p}{s}": "int" for p in ("browserSessions", "mobileAppSessions", "sessions",
                                  "browserPageViews", "mobileAppPageViews", "pageViews")
       for s in ("", "B2B")},
    **{f"{p}{s}": "decimal" for p in ("browserSessionPercentage", "mobileAppSessionPercentage",
                                      "sessionPercentage", "browserPageViewsPercentage",
                                      "mobileAppPageViewsPercentage", "pageViewsPercentage",
                                      "buyBoxPercentage", "unitSessionPercentage")
       for s in ("", "B2B")},
}
# section -> {source path: data type}
BUILTIN_FIELDS: dict[str, dict[str, str]] = {
    "asin": {**{f"salesByAsin.{k}": t for k, t in _ASIN_SALES.items()},
             **{f"trafficByAsin.{k}": t for k, t in _ASIN_TRAFFIC.items()}},
}

# Row identity fields: they become key columns, never metric columns. ("date" identifies the
# account-total rows, which are parsed but not stored.)
IDENTITY_FIELDS = {
    "asin": {"parentAsin": "Parent_ASIN", "childAsin": "Child_ASIN", "sku": "SKU"},
    "date": {"date": "Date"},
}

# Category of a metric, from its Amazon name (B2B suffix removed, lower case). First match wins,
# so the more specific rules come first. Anything unmatched is "Newly Introduced Metrics".
CATEGORY_RULES: tuple[tuple[str, str], ...] = (
    ("unitsessionpercentage", "Conversion"),
    ("orderitemsessionpercentage", "Conversion"),
    ("buybox", "Featured Offer / Buy Box"),
    ("featuredoffer", "Featured Offer / Buy Box"),
    ("pageview", "Page Views"),
    ("session", "Sessions"),
    ("unitsordered", "Units Ordered"),
    ("orderedproductsales", "Ordered Product Sales"),
    ("totalorderitems", "Order Items"),
    ("average", "Averages"),
    ("shipped", "Shipments"),
    ("refund", "Refunds"),
    ("claim", "A-to-z Claims"),
    ("feedback", "Customer Feedback"),
    ("offercount", "Listings"),
    ("parentitems", "Listings"),
)
NEW_CATEGORY = "Newly Introduced Metrics"

# ── column order ─────────────────────────────────────────────────────────────
# The table reads like business_reports: identification first, then its 18 metric columns in
# exactly business_reports' order, then the other Amazon metrics, then technical columns and
# `id` last. Columns added later for new Amazon metrics go after the last metric column.
HEAD_COLUMNS = ("marketplace", "brandname", "Date", "Parent_ASIN", "Child_ASIN", "SKU")
LEGACY_ORDER = (
    "Sessions__Total", "Sessions__Total__B2B",
    "Session_Percentage__Total", "Session_Percentage__Total__B2B",
    "Page_Views__Total", "Page_Views__Total__B2B",
    "Page_Views_Percentage__Total", "Page_Views_Percentage__Total__B2B",
    "Featured_Offer_Buy_Box_Percentage", "Featured_Offer_Buy_Box_Percentage__B2B",
    "Units_Ordered", "Units_Ordered__B2B",
    "Unit_Session_Percentage", "Unit_Session_Percentage__B2B",
    "Ordered_Product_Sales", "Ordered_Product_Sales__B2B",
    "Total_Order_Items", "Total_Order_Items__B2B",
)
EXTRA_ORDER = (
    "Browser_Sessions", "Browser_Sessions__B2B", "Mobile_App_Sessions", "Mobile_App_Sessions__B2B",
    "Browser_Session_Percentage", "Browser_Session_Percentage__B2B",
    "Mobile_App_Session_Percentage", "Mobile_App_Session_Percentage__B2B",
    "Browser_Page_Views", "Browser_Page_Views__B2B",
    "Mobile_App_Page_Views", "Mobile_App_Page_Views__B2B",
    "Browser_Page_Views_Percentage", "Browser_Page_Views_Percentage__B2B",
    "Mobile_App_Page_Views_Percentage", "Mobile_App_Page_Views_Percentage__B2B",
)
TAIL_COLUMNS = ("currency_code", "marketplace_id", "asin_granularity", "row_key", "extra_json",
                "report_id", "created_at", "updated_at", "id")
