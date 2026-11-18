"""Field naming, categories, types, value coercion and identifier safety."""

from __future__ import annotations

from decimal import Decimal

import pytest

from amazon_sales_traffic.config import field_mappings as F
from amazon_sales_traffic.database import models
from amazon_sales_traffic.parsers import normalizer as N
from amazon_sales_traffic.utils.validators import (ValidationError, identifier,
                                                   is_safe_identifier)

LEGACY = ["Sessions__Total", "Sessions__Total__B2B", "Session_Percentage__Total",
          "Session_Percentage__Total__B2B", "Page_Views__Total", "Page_Views__Total__B2B",
          "Page_Views_Percentage__Total", "Page_Views_Percentage__Total__B2B",
          "Featured_Offer_Buy_Box_Percentage", "Featured_Offer_Buy_Box_Percentage__B2B",
          "Units_Ordered", "Units_Ordered__B2B", "Unit_Session_Percentage",
          "Unit_Session_Percentage__B2B", "Ordered_Product_Sales", "Ordered_Product_Sales__B2B",
          "Total_Order_Items", "Total_Order_Items__B2B"]


def test_every_legacy_business_reports_column_is_produced():
    """The 18 metric columns of business_reports all exist in the new table."""
    cols = {m.normalized_column for m in models.builtin_mappings() if m.section == "asin"}
    assert set(LEGACY) <= cols


@pytest.mark.parametrize("source,column", [
    ("trafficByAsin.sessions", "Sessions__Total"),
    ("trafficByAsin.sessionsB2B", "Sessions__Total__B2B"),
    ("trafficByAsin.buyBoxPercentage", "Featured_Offer_Buy_Box_Percentage"),
    ("salesByAsin.orderedProductSalesB2B", "Ordered_Product_Sales__B2B"),
    ("trafficByAsin.browserSessionsB2B", "Browser_Sessions__B2B"),
    ("salesByAsin.shippedProductSales", "Shipped_Product_Sales"),
    ("trafficByDate.receivedNegativeFeedbackRate", "Received_Negative_Feedback_Rate"),
    ("salesByDate.averageSalesPerOrderItem", "Average_Sales_Per_Order_Item"),
    ("salesByAsin.netPPMValue2B2B", "Net_PPM_Value_2__B2B"),
    ("salesByAsin.3dViews", "M_3_D_Views"),
    ("salesByAsin.weird-name; DROP TABLE x", "Weird_Name_DROP_TABLE_X"),
])
def test_column_names(source, column):
    assert N.column_name(source) == column
    assert is_safe_identifier(N.column_name(source))


def test_column_name_is_bounded():
    assert len(N.column_name("salesByAsin." + "veryLongMetricName" * 10)) <= 64


@pytest.mark.parametrize("source,category", [
    ("trafficByAsin.sessions", "Sessions"),
    ("trafficByAsin.sessionPercentageB2B", "Sessions"),
    ("trafficByAsin.pageViewsPercentage", "Page Views"),
    ("trafficByAsin.buyBoxPercentage", "Featured Offer / Buy Box"),
    ("salesByAsin.unitsOrdered", "Units Ordered"),
    ("trafficByAsin.unitSessionPercentage", "Conversion"),
    ("trafficByDate.orderItemSessionPercentageB2B", "Conversion"),
    ("salesByAsin.orderedProductSales", "Ordered Product Sales"),
    ("salesByAsin.totalOrderItems", "Order Items"),
    ("salesByAsin.unitsShipped", "Shipments"),
    ("salesByAsin.refundRate", "Refunds"),
    ("salesByDate.claimsAmountB2B", "A-to-z Claims"),
    ("trafficByDate.feedbackReceived", "Customer Feedback"),
    ("salesByAsin.somethingNobodyKnows", F.NEW_CATEGORY),
])
def test_categories(source, category):
    assert N.category(source) == category


def test_display_name_and_segment():
    assert N.display_name("trafficByAsin.browserSessionsB2B") == "Browser Sessions – B2B"
    assert N.display_name("salesByAsin.unitsOrdered") == "Units Ordered – Total"
    assert N.segment("salesByAsin.unitsOrderedB2B") == "B2B"
    assert N.segment("salesByAsin.unitsOrdered") == "Total"


def test_type_inference_and_widening():
    assert N.infer_type({"int"}) == "int"
    assert N.infer_type({"int", "decimal"}) == "decimal"
    assert N.infer_type({"money"}) == "money"
    assert N.infer_type({"string"}) is None
    assert N.infer_type({"money", "int"}) is None
    assert N.infer_type(set()) is None
    assert N.widen("int", "decimal") == "decimal"
    assert N.widen("decimal", "int") == "decimal"
    assert N.widen("money", "int") is None


@pytest.mark.parametrize("value,dtype,expected", [
    (None, "int", (None, True)),
    (5, "int", (5, True)),
    ("7", "int", (7, True)),
    (5.0, "int", (5, True)),
    (5.5, "int", (None, False)),
    (True, "int", (None, False)),
    (2 ** 40, "int", (None, False)),
    (12.34567, "decimal", (Decimal("12.3457"), True)),
    ("abc", "decimal", (None, False)),
    (float("nan"), "decimal", (None, False)),
    ({"amount": 19.999, "currencyCode": "USD"}, "money", (Decimal("20.00"), True)),
    ({"amount": None, "currencyCode": "USD"}, "money", (None, True)),
    (19.99, "money", (None, False)),
])
def test_coerce(value, dtype, expected):
    assert N.coerce(value, dtype) == expected


def test_identifier_whitelist_blocks_injection():
    assert identifier("Sessions__Total") == "`Sessions__Total`"
    for bad in ("a`b", "x; DROP TABLE y", "1abc", "", "a b", "a" * 65, "näme"):
        with pytest.raises(ValidationError):
            identifier(bad)
    assert not is_safe_identifier("Date")                 # reserved word
