"""Parsing report documents and turning them into database rows."""

from __future__ import annotations

import datetime as dt
import gzip
import json
from decimal import Decimal

import pytest
from conftest import DE_ID, UK_ID, US_ID, asin_row, make_settings, report_doc

from amazon_sales_traffic.config import marketplaces as M
from amazon_sales_traffic.parsers import report_parser
from amazon_sales_traffic.services.sales_traffic_service import SyncRunner, WorkItem


def runner(**kw):
    return SyncRunner(make_settings(**kw), "range", dry_run=True)


def rows_for(doc, market="US", day="2026-11-16", **kw):
    r = runner(**kw)
    parsed = report_parser.parse(doc)
    item = WorkItem(M.BY_CODE[market], dt.date.fromisoformat(day), report_id="R1")
    facts, skipped = r.build_fact_rows(parsed, item, None)
    return {f["row_key"]: f for f in facts}, skipped, parsed


def test_flattening_keeps_money_objects_whole():
    parsed = report_parser.parse(report_doc())
    row = parsed.sections["asin"][0]
    assert row.identity == {"parentAsin": "B0000000P1", "childAsin": "B000000001"}
    assert row.fields["salesByAsin.orderedProductSales"] == {"amount": 39.98,
                                                             "currencyCode": "USD"}
    assert row.fields["trafficByAsin.sessionsB2B"] == 0
    kinds = parsed.field_kinds("asin")
    assert kinds["salesByAsin.orderedProductSales"] == {"money"}
    assert kinds["trafficByAsin.buyBoxPercentage"] == {"decimal"}


def test_all_known_metrics_land_in_legacy_columns():
    facts, skipped, _ = rows_for(report_doc())
    r = facts["B000000001"]
    assert skipped == 0
    assert r["Sessions__Total"] == 10 and r["Sessions__Total__B2B"] == 0
    assert r["Page_Views__Total"] == 20
    assert r["Session_Percentage__Total"] == Decimal("0.4500")
    assert r["Featured_Offer_Buy_Box_Percentage"] == Decimal("100.0000")
    assert r["Units_Ordered"] == 2 and r["Total_Order_Items"] == 2
    assert r["Unit_Session_Percentage"] == Decimal("20.0000")
    assert r["Ordered_Product_Sales"] == Decimal("39.98")
    assert r["Ordered_Product_Sales__B2B"] == Decimal("0.00")
    assert r["Browser_Sessions"] == 5 and r["Mobile_App_Sessions"] == 5
    assert r["currency_code"] == "USD" and r["marketplace"] == "US"
    assert r["Parent_ASIN"] == "B0000000P1" and r["SKU"] is None
    assert r["extra_json"] is None                          # account totals are not mixed in


def test_missing_fields_and_nulls_stay_null_not_zero():
    row = asin_row("B000000003", "B0000000P3")
    del row["trafficByAsin"]["sessionsB2B"]                 # absent
    row["salesByAsin"]["unitsOrderedB2B"] = None            # explicit null
    row["salesByAsin"]["orderedProductSalesB2B"] = {"amount": None, "currencyCode": "USD"}
    facts, _, _ = rows_for(report_doc(rows=[row]))
    r = facts["B000000003"]
    assert "Sessions__Total__B2B" not in r                  # not sent -> not overwritten
    assert r["Units_Ordered__B2B"] is None
    assert r["Ordered_Product_Sales__B2B"] is None


def test_invalid_values_are_preserved_in_extra_json():
    row = asin_row("B000000004", "B0000000P4")
    row["trafficByAsin"]["sessions"] = "lots"               # not a number
    row["salesByAsin"]["unitsOrdered"] = 2.5                # not an integer
    row["trafficByAsin"]["pageViews"] = 10 ** 12            # overflows INT
    facts, _, _ = rows_for(report_doc(rows=[row]))
    r = facts["B000000004"]
    assert "Sessions__Total" not in r and "Units_Ordered" not in r
    extra = json.loads(r["extra_json"])
    assert extra["_invalid"] == {"trafficByAsin.sessions": "lots",
                                 "salesByAsin.unitsOrdered": 2.5,
                                 "trafficByAsin.pageViews": 10 ** 12}


def test_new_and_unknown_fields_go_to_extra_json_until_mapped():
    row = asin_row("B000000005", "B0000000P5", unitsShipped=7)
    row["trafficByAsin"]["brandNewMetric"] = 1.5
    row["title"] = "Some product"
    facts, _, _ = rows_for(report_doc(rows=[row]))
    extra = json.loads(facts["B000000005"]["extra_json"])
    assert extra == {"salesByAsin.unitsShipped": 7, "trafficByAsin.brandNewMetric": 1.5,
                     "title": "Some product"}


def test_multiple_marketplaces_keep_their_own_identity_and_currency():
    uk, _, _ = rows_for(report_doc(UK_ID), market="UK")
    de, _, _ = rows_for(report_doc(DE_ID), market="DE")
    assert uk["B000000001"]["marketplace"] == "UK"
    assert uk["B000000001"]["marketplace_id"] == UK_ID
    assert uk["B000000001"]["currency_code"] == "GBP"
    assert de["B000000001"]["currency_code"] == "EUR"


@pytest.mark.parametrize("gran,expected", [("CHILD", "B000000001"),
                                           ("SKU", "B000000001|SKU-1"),
                                           ("PARENT", "B0000000P1")])
def test_row_key_follows_granularity(gran, expected):
    row = asin_row("B000000001", "B0000000P1")
    row["sku"] = "SKU-1"
    facts, _, _ = rows_for(report_doc(rows=[row], granularity=gran), asin_granularity=gran)
    assert list(facts) == [expected]
    assert facts[expected]["asin_granularity"] == gran


def test_rows_without_identifiers_and_duplicates_are_counted_as_skipped():
    good = asin_row("B000000001", "B0000000P1")
    no_child = asin_row(None, "B0000000P1")
    dup = asin_row("B000000001", "B0000000P1", sessions=99)
    facts, skipped, _ = rows_for(report_doc(rows=[good, no_child, dup]))
    assert skipped == 2
    assert facts["B000000001"]["Sessions__Total"] == 99     # last one kept


def test_report_for_another_marketplace_or_day_is_rejected():
    r = runner()
    item = WorkItem(M.BY_CODE["US"], dt.date(2026, 11, 16))
    with pytest.raises(report_parser.ReportFormatError):
        r._validate(report_parser.parse(report_doc(UK_ID)), item)
    with pytest.raises(report_parser.ReportFormatError):
        r._validate(report_parser.parse(report_doc(day="2026-11-15")), item)


def test_load_file_reads_gzip_and_plain(tmp_path):
    doc = report_doc()
    plain = tmp_path / "r.json"
    plain.write_text(json.dumps(doc))
    gz = tmp_path / "r.json.gz"
    gz.write_bytes(gzip.compress(json.dumps(doc).encode()))
    assert len(report_parser.load_file(plain).sections["asin"]) == 2
    assert len(report_parser.load_file(gz).sections["date"]) == 1
    assert report_parser.load_bytes(gz.read_bytes()).marketplace_ids == [US_ID]


def test_malformed_documents_raise():
    with pytest.raises(report_parser.ReportFormatError):
        report_parser.load_bytes(b"not json")
    with pytest.raises(report_parser.ReportFormatError):
        report_parser.parse({"salesAndTrafficByAsin": {"not": "a list"}})
    with pytest.raises(report_parser.ReportFormatError):
        report_parser.parse({"reportSpecification": {"reportType": "GET_OTHER"}})


def test_unknown_top_level_sections_are_reported():
    doc = report_doc()
    doc["salesAndTrafficByRegion"] = []
    assert report_parser.parse(doc).unknown_sections == ["salesAndTrafficByRegion"]
