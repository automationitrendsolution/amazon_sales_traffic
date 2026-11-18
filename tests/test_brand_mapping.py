"""Brand resolution: Catalog Items API with a per-marketplace cache."""

from __future__ import annotations

import datetime as dt

import pytest
from conftest import make_settings

from amazon_sales_traffic.api import catalog
from amazon_sales_traffic.api.sp_api_client import ApiError, AuthError
from amazon_sales_traffic.config import marketplaces as M
from amazon_sales_traffic.services import brand_mapping_service as B

US = M.BY_CODE["US"]
CATALOG = {"B000000001": {"brand": None, "parent": "B0000000P1"},       # child without brand
           "B000000002": {"brand": "EcoNour", "parent": "B0000000P1"},
           "B0000000P1": {"brand": "EcoNour", "parent": None},
           "B000000003": {"brand": "Autovir", "parent": None}}


@pytest.fixture
def calls(monkeypatch):
    seen = []

    def fake(client, marketplace_id, asins):
        seen.append(list(asins))
        return {a: CATALOG[a] for a in asins if a in CATALOG}
    monkeypatch.setattr(catalog, "brands", fake)
    return seen


def resolver(**kw):
    return B.BrandResolver(make_settings(**kw), client=object(), market=US)


def test_child_brand_then_parent_brand_then_null(calls):
    r = resolver()
    r.resolve(None, [("B000000001", "B0000000P1"), ("B000000003", None), ("B00000000X", None)])
    assert r.brand_for("B000000003", None) == "Autovir"
    assert r.brand_for("B000000001", "B0000000P1") == "EcoNour"       # via parent
    assert r.brand_for("B000000001", None) == "EcoNour"              # parent learned from API
    assert r.brand_for("B00000000X", None) is None                   # never guessed
    assert len(calls) == 1                                           # one call for 4 ASINs


def test_batches_of_twenty_and_invalid_asins_ignored(calls):
    r = resolver()
    pairs = [(f"B{i:09d}", None) for i in range(45)] + [("not-an-asin", None), ("", None)]
    r.resolve(None, pairs)
    assert [len(c) for c in calls] == [20, 20, 5]


def test_already_resolved_asins_are_not_looked_up_again(calls):
    r = resolver()
    r.resolve(None, [("B000000003", None)])
    r.resolve(None, [("B000000003", None)])
    assert len(calls) == 1


def test_auth_error_disables_lookup_without_failing(monkeypatch):
    def refuse(*a, **k):
        raise AuthError("no Product Listing role", status=403)
    monkeypatch.setattr(catalog, "brands", refuse)
    r = resolver()
    r.resolve(None, [("B000000001", None), ("B000000002", None)])
    assert r.enabled is False and r.brand_for("B000000001", None) is None


def test_api_error_keeps_null_and_continues(monkeypatch):
    def flaky(client, mid, asins):
        raise ApiError("500")
    monkeypatch.setattr(catalog, "brands", flaky)
    r = resolver()
    r.resolve(None, [("B000000001", None)])
    assert r.enabled is True and r.brand_for("B000000001", None) is None


def test_lookup_can_be_switched_off(calls):
    r = resolver(brand_lookup=False)
    r.resolve(None, [("B000000003", None)])
    assert calls == [] and r.brand_for("B000000003", None) is None


@pytest.mark.mysql
def test_brands_already_in_the_table_are_not_looked_up(db_settings, db, calls):
    from conftest import query, report_doc

    from amazon_sales_traffic.parsers import report_parser
    from amazon_sales_traffic.services.sales_traffic_service import SyncRunner, WorkItem

    runner = SyncRunner(db_settings, "range")
    runner.evolution.prepare(db)
    item = WorkItem(US, dt.date(2026, 11, 15), report_id="R1")
    first = B.BrandResolver(db_settings, client=object(), market=US)
    runner.load_report(db, report_parser.parse(report_doc(day="2026-11-15")), item, first)
    assert len(calls) == 1                                    # children + parent, one call
    assert query(db, f"SELECT DISTINCT brandname FROM `{db_settings.table}`") == (("EcoNour",),)

    # Next run (new resolver): both children already carry a brand in the table - no API call.
    second = B.BrandResolver(db_settings, client=object(), market=US)
    second.resolve(db, [("B000000001", "B0000000P1"), ("B000000002", "B0000000P1")])
    assert len(calls) == 1 and second.brand_for("B000000002", None) == "EcoNour"
