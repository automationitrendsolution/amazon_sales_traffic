"""The one table: creation, indexes, upserts, duplicate prevention, transactions (real MySQL)."""

from __future__ import annotations

import datetime as dt

import pytest
from conftest import asin_row, query, report_doc

from amazon_sales_traffic.config import marketplaces as M
from amazon_sales_traffic.database import migrations
from amazon_sales_traffic.database import repository as repo
from amazon_sales_traffic.database.connection import run_in_transaction
from amazon_sales_traffic.parsers import report_parser
from amazon_sales_traffic.services.sales_traffic_service import SyncRunner, WorkItem
from amazon_sales_traffic.services.schema_evolution_service import SchemaEvolution
from amazon_sales_traffic.utils.validators import ValidationError

pytestmark = pytest.mark.mysql


def load(s, conn, doc, day="2026-11-16", market="US", brand=None):
    r = SyncRunner(s, "range")
    r.evolution.prepare(conn)
    item = WorkItem(M.BY_CODE[market], dt.date.fromisoformat(day), report_id=f"R-{day}")
    return r.load_report(conn, report_parser.parse(doc), item, brand)


def test_only_one_table_with_its_indexes(db_settings, db):
    SchemaEvolution(db_settings).prepare(db)
    t = db_settings.table
    names = {r[0] for r in query(db, "SELECT table_name FROM information_schema.tables "
                                     "WHERE table_schema = DATABASE() AND table_name LIKE %s",
                                 (t + "%",))}
    assert names == {t}
    idx = {(r[0], r[1]) for r in query(
        db, "SELECT index_name, GROUP_CONCAT(column_name ORDER BY seq_in_index) FROM "
            "information_schema.statistics WHERE table_schema = DATABASE() AND table_name = %s "
            "GROUP BY index_name", (t,))}
    assert ("uq_market_day_product", "marketplace,Date,asin_granularity,row_key") in idx
    for name, cols in [("idx_date", "Date"), ("idx_child_date", "Child_ASIN,Date"),
                       ("idx_parent_date", "Parent_ASIN,Date"), ("idx_sku", "SKU"),
                       ("idx_brand_date", "brandname,Date"),
                       ("idx_market_brand_date", "marketplace,brandname,Date")]:
        assert (name, cols) in idx
    types = dict(query(db, "SELECT column_name, column_type FROM information_schema.columns "
                           "WHERE table_schema = DATABASE() AND table_name = %s", (t,)))
    assert types["Ordered_Product_Sales"] == "decimal(18,2)"
    assert types["Unit_Session_Percentage"] == "decimal(14,4)"
    assert types["Sessions__Total"] == "int"
    assert types["Date"] == "date"
    assert {"marketplace", "brandname"} <= set(types)


def test_upsert_prevents_duplicates_and_counts_correctly(db_settings, db):
    t = db_settings.table
    first = load(db_settings, db, report_doc())
    assert (first["inserted"], first["updated"], first["unchanged"]) == (2, 0, 0)
    again = load(db_settings, db, report_doc())
    assert (again["inserted"], again["updated"], again["unchanged"]) == (0, 0, 2)
    changed = report_doc(rows=[asin_row("B000000001", "B0000000P1", sessions=50),
                               asin_row("B000000002", "B0000000P1", sessions=4, units=0,
                                        sales=0.0)])
    third = load(db_settings, db, changed)
    assert (third["inserted"], third["updated"], third["unchanged"]) == (0, 1, 1)
    assert query(db, f"SELECT COUNT(*) FROM `{t}`") == ((2,),)
    assert query(db, f"SELECT Sessions__Total FROM `{t}` WHERE Child_ASIN = 'B000000001'") == \
        ((50,),)


def test_same_asin_in_two_marketplaces_and_days_are_separate_rows(db_settings, db):
    load(db_settings, db, report_doc(), market="US")
    load(db_settings, db, report_doc("A1F83G8C2ARO7P"), market="UK")
    load(db_settings, db, report_doc(day="2026-11-15"), day="2026-11-15")
    rows = query(db, f"SELECT marketplace, Date, COUNT(*) FROM `{db_settings.table}` "
                     f"GROUP BY marketplace, Date ORDER BY 1, 2")
    assert rows == (("UK", dt.date(2026, 11, 16), 2), ("US", dt.date(2026, 11, 15), 2),
                    ("US", dt.date(2026, 11, 16), 2))


def test_null_from_amazon_never_erases_a_stored_value(db_settings, db):
    load(db_settings, db, report_doc())
    row = asin_row("B000000001", "B0000000P1")
    row["trafficByAsin"]["sessions"] = None
    del row["salesByAsin"]["unitsOrdered"]
    load(db_settings, db, report_doc(rows=[row]))
    assert query(db, f"SELECT Sessions__Total, Units_Ordered FROM `{db_settings.table}` "
                     f"WHERE Child_ASIN = 'B000000001'") == ((10, 2),)


def test_reparented_child_stays_one_row(db_settings, db):
    load(db_settings, db, report_doc(rows=[asin_row("B000000001", "B0000000P1")]))
    load(db_settings, db, report_doc(rows=[asin_row("B000000001", "B0000000P9")]))
    assert query(db, f"SELECT Parent_ASIN FROM `{db_settings.table}`") == (("B0000000P9",),)


def test_day_is_atomic_on_failure(db_settings, db):
    SchemaEvolution(db_settings).prepare(db)
    t = db_settings.table

    def work(cur):
        repo.upsert(cur, t, [{"marketplace": "US", "marketplace_id": "X", "Date":
                              dt.date(2026, 1, 1), "asin_granularity": "CHILD", "row_key": "A"}],
                    ["marketplace", "marketplace_id", "Date", "asin_granularity", "row_key"],
                    ("marketplace", "Date", "asin_granularity", "row_key"), (), 500)
        raise RuntimeError("boom after the insert")
    with pytest.raises(RuntimeError):
        run_in_transaction(db, work)
    assert query(db, f"SELECT COUNT(*) FROM `{t}`") == ((0,),)


def test_overflowing_values_do_not_fail_the_batch(db_settings, db):
    row = asin_row("B000000001", "B0000000P1")
    row["trafficByAsin"]["sessionPercentage"] = 1e20
    result = load(db_settings, db, report_doc(rows=[row]))
    assert result["inserted"] == 1
    assert query(db, f"SELECT Session_Percentage__Total, JSON_EXTRACT(extra_json, "
                     f"'$._invalid.\"trafficByAsin.sessionPercentage\"') IS NOT NULL FROM "
                     f"`{db_settings.table}`") == ((None, 1),)


def test_migrations_refuse_foreign_tables_and_bad_identifiers(db_settings, db):
    SchemaEvolution(db_settings).prepare(db)
    t = db_settings.table
    with db.cursor() as cur:
        with pytest.raises(migrations.MigrationError):
            migrations.add_metric_column(cur, db_settings, "business_reports", "X", "int", "x")
        with pytest.raises(ValidationError):
            migrations.add_metric_column(cur, db_settings, t, "x`; DROP TABLE y; --", "int", "x")
        with pytest.raises(migrations.MigrationError):
            migrations.widen_metric_column(cur, db_settings, t, "Ordered_Product_Sales",
                                           "money", "int")
        assert migrations.add_metric_column(cur, db_settings, t, "Sessions__Total", "int",
                                            "x") is None


def test_brands_are_reused_and_backfilled_from_the_table(db_settings, db):
    t = db_settings.table
    load(db_settings, db, report_doc(day="2026-11-15"), day="2026-11-15")      # no brand yet
    query(db, f"UPDATE `{t}` SET brandname = 'EcoNour' WHERE Date = '2026-11-15' "
              f"AND Child_ASIN = 'B000000001'")
    n = run_in_transaction(db, lambda cur: repo.backfill_brands(cur, t, "US"))
    assert n == 0                                            # B000000002 has no brand anywhere
    load(db_settings, db, report_doc(day="2026-11-16"))
    n = run_in_transaction(db, lambda cur: repo.backfill_brands(cur, t, "US"))
    assert n == 1                                            # 16th's B000000001 got it
    with db.cursor() as cur:
        assert repo.known_brands(cur, t, "US", ["B000000001", "B000000002"]) == \
            {"B000000001": "EcoNour"}


def test_loaded_days_and_last_loaded(db_settings, db):
    t = db_settings.table
    load(db_settings, db, report_doc(day="2026-11-15"), day="2026-11-15")
    load(db_settings, db, report_doc("A1F83G8C2ARO7P", day="2026-11-16"), market="UK")
    with db.cursor() as cur:
        days = repo.loaded_days(cur, t, "US", "CHILD", dt.date(2026, 11, 1),
                                dt.date(2026, 11, 30))
        last = repo.last_loaded(cur, t, "CHILD")
    assert list(days) == [dt.date(2026, 11, 15)]
    assert last["UK"][0] == dt.date(2026, 11, 16) and last["US"][0] == dt.date(2026, 11, 15)


def test_case_sensitive_skus_are_separate_rows(db_settings, db):
    s = db_settings
    s.asin_granularity = "SKU"
    rows = [asin_row("B000000001", "B0000000P1"), asin_row("B000000001", "B0000000P1")]
    rows[0]["sku"], rows[1]["sku"] = "abc-1", "ABC-1"
    result = load(s, db, report_doc(rows=rows, granularity="SKU"))
    assert result["inserted"] == 2


def test_columns_follow_business_reports_order_and_new_metrics_stay_grouped(db_settings, db):
    from amazon_sales_traffic.config import field_mappings as F
    t = db_settings.table
    load(db_settings, db, report_doc(rows=[asin_row("B000000001", "B0000000P1",
                                                    unitsShipped=3)]))
    order = [r[0] for r in query(db, "SELECT column_name FROM information_schema.columns WHERE "
                                     "table_schema = DATABASE() AND table_name = %s ORDER BY "
                                     "ordinal_position", (t,))]
    assert order[:6] == list(F.HEAD_COLUMNS)
    assert order[6:24] == list(F.LEGACY_ORDER)                     # exactly business_reports
    assert order[-1] == "id"
    assert order.index("Units_Shipped") < order.index("currency_code")   # with the metrics

    # A table in any other order is put back, with its data intact.
    query(db, f"ALTER TABLE `{t}` MODIFY COLUMN `Sessions__Total` INT NULL "
              f"COMMENT 'trafficByAsin.sessions' AFTER `report_id`")
    assert SchemaEvolution(db_settings).prepare(db) == [
        f"reordered {t} columns like business_reports"]
    assert SchemaEvolution(db_settings).prepare(db) == []
    assert query(db, f"SELECT Sessions__Total FROM `{t}`") == ((10,),)
