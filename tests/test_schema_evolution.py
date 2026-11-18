"""Dynamic field detection (pure) and schema evolution against a real MySQL."""

from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal

import pytest
from conftest import US_ID, asin_row, query, report_doc

from amazon_sales_traffic.config import marketplaces as M
from amazon_sales_traffic.database import models
from amazon_sales_traffic.database import repository as repo
from amazon_sales_traffic.parsers import report_parser
from amazon_sales_traffic.services import field_detection_service as detection
from amazon_sales_traffic.services.sales_traffic_service import SyncRunner, WorkItem
from amazon_sales_traffic.services.schema_evolution_service import SchemaEvolution


def builtins():
    return {m.key: m for m in models.builtin_mappings()}


def detect(doc, section="asin", mappings=None, auto=True):
    return detection.detect(report_parser.parse(doc), section, mappings or builtins(), "US", auto)


# ── detection rules (no database) ────────────────────────────────────────────
def test_known_report_has_no_changes():
    d = detect(report_doc())
    assert not d.changed and not d.missing
    assert len(d.seen) == len(models.builtin_mappings())


def test_new_numeric_field_is_detected_normalised_categorised_and_approved():
    doc = report_doc(rows=[asin_row("B000000001", "P000000001", unitsShipped=3),
                           asin_row("B000000002", "P000000001", unitsShipped=None)])
    d = detect(doc)
    assert [m.source_field for m in d.approved] == ["salesByAsin.unitsShipped"]
    m = d.approved[0]
    assert (m.normalized_column, m.category, m.segment, m.data_type, m.status) == \
        ("Units_Shipped", "Shipments", "Total", "int", "active")


def test_new_text_field_is_held_for_review():
    row = asin_row("B000000001", "P000000001")
    row["salesByAsin"]["salesChannel"] = "Amazon.com"
    d = detect(report_doc(rows=[row]))
    assert [m.source_field for m in d.review] == ["salesByAsin.salesChannel"]
    assert "not plain numbers" in d.review[0].notes


def test_suspected_rename_is_flagged_not_merged():
    """sessions disappears and sessionz appears: never mapped onto Sessions__Total."""
    row = asin_row("B000000001", "P000000001")
    row["trafficByAsin"]["sessionz"] = row["trafficByAsin"].pop("sessions")
    d = detect(report_doc(rows=[row]))
    assert [m.source_field for m in d.missing] == ["trafficByAsin.sessions"]
    assert [m.source_field for m in d.review] == ["trafficByAsin.sessionz"]
    assert "possible rename of trafficByAsin.sessions" in d.review[0].notes
    assert d.review[0].normalized_column != "Sessions__Total"
    assert not d.approved


def test_ambiguous_column_collision_is_flagged():
    """A new path whose derived column is already owned by another field."""
    row = asin_row("B000000001", "P000000001")
    row["salesByAsin"]["sessions"] = 4          # would also become Sessions__Total
    d = detect(report_doc(rows=[row]))
    assert [m.source_field for m in d.review] == ["salesByAsin.sessions"]
    assert "ambiguous" in d.review[0].notes


def test_two_new_fields_wanting_one_column_are_both_held():
    row = asin_row("B000000001", "P000000001")
    row["salesByAsin"]["newThing"] = 1
    row["trafficByAsin"]["newThing"] = 2
    d = detect(report_doc(rows=[row]))
    assert sorted(m.source_field for m in d.review) == ["salesByAsin.newThing",
                                                         "trafficByAsin.newThing"]


def test_null_only_field_is_observed_until_it_has_a_type():
    row = asin_row("B000000001", "P000000001", futureMetric=None)
    d = detect(report_doc(rows=[row]))
    assert [m.status for m in d.observing] == ["observing"]
    mappings = {**builtins(), **{m.key: m for m in d.observing}}
    row2 = asin_row("B000000001", "P000000001", futureMetric=12)
    d2 = detect(report_doc(rows=[row2]), mappings=mappings)
    assert [m.source_field for m in d2.approved] == ["salesByAsin.futureMetric"]


def test_auto_approve_off_holds_everything():
    doc = report_doc(rows=[asin_row("B000000001", "P000000001", unitsShipped=3)])
    d = detect(doc, auto=False)
    assert not d.approved and "AUTO_APPROVE" in d.review[0].notes


def test_int_field_reporting_decimals_is_widened():
    row = asin_row("B000000001", "P000000001")
    row["trafficByAsin"]["sessions"] = 10.5
    d = detect(report_doc(rows=[row]))
    assert [(w.mapping.source_field, w.old_type, w.new_type) for w in d.widen] == \
        [("trafficByAsin.sessions", "int", "decimal")]


def test_reserved_structural_name_is_never_used():
    row = asin_row("B000000001", "P000000001")
    row["salesByAsin"]["reportId"] = 5          # -> Report_Id, fine
    row["salesByAsin"]["date"] = 5              # -> Date: structural column
    d = detect(report_doc(rows=[row]))
    assert "salesByAsin.date" in [m.source_field for m in d.review]


# ── evolution against MySQL ──────────────────────────────────────────────────
def load(s, conn, doc, day="2026-11-16", market="US"):
    r = SyncRunner(s, "range")
    r.evolution.prepare(conn)
    item = WorkItem(M.BY_CODE[market], dt.date.fromisoformat(day), report_id=f"R-{day}")
    return r, r.load_report(conn, report_parser.parse(doc), item, None)


def columns(conn, table):
    return {c: (tp, cm) for c, tp, cm in query(
        conn, "SELECT column_name, column_type, column_comment FROM information_schema.columns "
              "WHERE table_schema = DATABASE() AND table_name = %s", (table,))}


@pytest.mark.mysql
def test_new_metric_end_to_end(db_settings, db):
    s, t = db_settings, db_settings.table
    load(s, db, report_doc(day="2026-11-15"), day="2026-11-15")      # history first
    before = query(db, f"SELECT Child_ASIN, Sessions__Total, Ordered_Product_Sales FROM "
                       f"`{t}` ORDER BY Child_ASIN")

    doc = report_doc(day="2026-11-16", rows=[
        asin_row("B000000001", "B0000000P1", unitsShipped=7, shippedProductSales={
            "amount": 12.5, "currencyCode": "USD"})])
    r, result = load(s, db, doc)
    assert result["inserted"] == 1

    # 1-4: detected, normalised, column created with the right type; the comment is the mapping
    cols = columns(db, t)
    assert cols["Units_Shipped"] == ("int", "salesByAsin.unitsShipped")
    assert cols["Shipped_Product_Sales"] == ("decimal(18,2)", "salesByAsin.shippedProductSales")
    # 5: data saved
    assert query(db, f"SELECT Units_Shipped, Shipped_Product_Sales, extra_json FROM `{t}` "
                     f"WHERE Date = '2026-11-16'") == ((7, Decimal("12.50"), None),)
    # 6: the mapping (rebuilt from the table) knows the field, with its category
    fresh = SchemaEvolution(s)
    fresh.load(db)
    m = fresh.mappings[("asin", "salesByAsin.unitsShipped")]
    assert (m.normalized_column, m.category, m.segment, m.data_type, m.mapping_source) == \
        ("Units_Shipped", "Shipments", "Total", "int", "auto")
    # 7: historical rows untouched (new column NULL there, nothing else changed)
    after = query(db, f"SELECT Child_ASIN, Sessions__Total, Ordered_Product_Sales FROM `{t}` "
                      f"WHERE Date = '2026-11-15' ORDER BY Child_ASIN")
    assert after == before
    assert query(db, f"SELECT COUNT(*) FROM `{t}` WHERE Date = '2026-11-15' "
                     f"AND Units_Shipped IS NOT NULL") == ((0,),)
    # only the one table exists
    names = {r[0] for r in query(db, "SELECT table_name FROM information_schema.tables WHERE "
                                     "table_schema = DATABASE() AND table_name LIKE %s",
                                 (t + "%",))}
    assert names == {t}


@pytest.mark.mysql
def test_renamed_field_is_preserved_in_raw_json_and_flagged(db_settings, db, caplog):
    s, t = db_settings, db_settings.table
    load(s, db, report_doc(day="2026-11-15"), day="2026-11-15")
    row = asin_row("B000000001", "B0000000P1", sessions=33)
    row["trafficByAsin"]["sessionz"] = row["trafficByAsin"].pop("sessions")
    with caplog.at_level("WARNING", logger="amazon_sales_traffic"):
        load(s, db, report_doc(day="2026-11-16", rows=[row]))

    sessions, extra = query(db, f"SELECT Sessions__Total, extra_json FROM `{t}` "
                                f"WHERE Date = '2026-11-16'")[0]
    assert sessions is None                                   # NOT written into Sessions__Total
    assert json.loads(extra)["trafficByAsin.sessionz"] == 33  # preserved
    assert "Sessionz" not in columns(db, t)                   # no column created
    assert any("possible rename of trafficByAsin.sessions" in r.getMessage()
               for r in caplog.records)
    with db.cursor() as cur:
        held = dict(repo.held_fields(cur, t, dt.date(2026, 1, 1)))
    assert held == {"trafficByAsin.sessionz": 1}


@pytest.mark.mysql
def test_approving_a_held_field_creates_column_and_moves_stored_values(db_settings, db):
    s, t = db_settings, db_settings.table
    row = asin_row("B000000001", "B0000000P1")
    row["salesByAsin"]["salesChannelCount"] = 41
    s.auto_approve_fields = False                            # everything new is held
    load(s, db, report_doc(rows=[row]))
    assert "Sales_Channel_Count" not in columns(db, t)
    message = SchemaEvolution(s).decide(db, "salesByAsin.salesChannelCount", "approve")
    assert "1 stored rows" in message
    assert query(db, f"SELECT Sales_Channel_Count, extra_json FROM `{t}`") == ((41, None),)
    assert columns(db, t)["Sales_Channel_Count"][1] == "salesByAsin.salesChannelCount"
    with pytest.raises(ValueError, match="already stored"):
        SchemaEvolution(s).decide(db, "salesByAsin.salesChannelCount", "approve")


@pytest.mark.mysql
def test_map_field_onto_explicit_column(db_settings, db):
    s, t = db_settings, db_settings.table
    row = asin_row("B000000001", "B0000000P1")
    row["salesByAsin"]["sessions"] = 4                # ambiguous with Sessions__Total -> held
    load(s, db, report_doc(rows=[row]))
    msg = SchemaEvolution(s).decide(db, "salesByAsin.sessions", "map", "Sales_Section_Sessions")
    assert "Sales_Section_Sessions" in msg
    assert query(db, f"SELECT Sales_Section_Sessions FROM `{t}`") == ((4,),)
    with pytest.raises(ValueError):
        SchemaEvolution(s).decide(db, "salesByAsin.sessions", "map", "Date")


@pytest.mark.mysql
def test_widening_keeps_values_and_mapping(db_settings, db):
    s, t = db_settings, db_settings.table
    load(s, db, report_doc(day="2026-11-15"), day="2026-11-15")
    row = asin_row("B000000001", "B0000000P1")
    row["trafficByAsin"]["sessions"] = 10.5
    load(s, db, report_doc(day="2026-11-16", rows=[row]))
    assert columns(db, t)["Sessions__Total"] == ("decimal(14,4)", "trafficByAsin.sessions")
    vals = query(db, f"SELECT Date, Sessions__Total FROM `{t}` WHERE Child_ASIN = 'B000000001' "
                     f"ORDER BY Date")
    assert [float(v) for _, v in vals] == [10.0, 10.5]


@pytest.mark.mysql
def test_prepare_is_idempotent(db_settings, db):
    assert SchemaEvolution(db_settings).prepare(db) == [f"created table {db_settings.table}"]
    assert SchemaEvolution(db_settings).prepare(db) == []
