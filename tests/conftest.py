"""Shared fixtures. SP-API is always mocked; MySQL tests need a disposable database.

Database tests (marked `mysql`) run only when AST_TEST_DB_HOST is set, e.g. against a throwaway
local server:

    AST_TEST_DB_HOST=127.0.0.1 AST_TEST_DB_PORT=33999 AST_TEST_DB_USER=root \
    AST_TEST_DB_NAME=ast_test uv run pytest

Each test gets its own random table prefix and drops only the tables carrying that prefix.
"""

from __future__ import annotations

import copy
import datetime as dt
import os
import tempfile
import uuid
from pathlib import Path

import pymysql
import pytest

from amazon_sales_traffic.api import reports as reports_mod
from amazon_sales_traffic.api import sp_api_client
from amazon_sales_traffic.config.settings import Settings
from amazon_sales_traffic.services import brand_mapping_service
from amazon_sales_traffic.utils import retry

US_ID, UK_ID, DE_ID = "ATVPDKIKX0DER", "A1F83G8C2ARO7P", "A1PA6795UKMFR9"
CURRENCY = {US_ID: "USD", UK_ID: "GBP", DE_ID: "EUR"}


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    """Retries and polling run instantly in tests."""
    slept = []

    def fake_sleep(seconds):
        slept.append(seconds)
        retry.check_stop()
    for module in (sp_api_client, reports_mod, brand_mapping_service):
        monkeypatch.setattr(module, "sleep", fake_sleep)
    retry.STOP.clear()
    yield slept
    retry.STOP.clear()


def make_settings(**overrides) -> Settings:
    base = dict(client_id="amzn1.application-oa2-client.test", client_secret="secret-client-xyz",
                region_tokens={"na": "Atzr|na-refresh-token-1234567890",
                               "eu": "Atzr|eu-refresh-token-1234567890"},
                requested_markets=(), db_host="", db_name="", db_user="",
                table="ast_unit", retry_count=3, poll_seconds=5, lookback_days=3,
                log_dir=Path(tempfile.mkdtemp(prefix="ast-test-logs-")))
    base.update(overrides)
    return Settings(**base)


@pytest.fixture
def settings():
    return make_settings()


# ── synthetic Sales & Traffic documents (structure of the live 2026-11 reports) ─
def money(amount, currency="USD"):
    return {"amount": amount, "currencyCode": currency}


def asin_row(child, parent, sessions=10, units=2, sales=39.98, currency="USD", **extra_sales):
    return {
        "parentAsin": parent, "childAsin": child,
        "salesByAsin": {"unitsOrdered": units, "unitsOrderedB2B": 0,
                        "orderedProductSales": money(sales, currency),
                        "orderedProductSalesB2B": money(0.0, currency),
                        "totalOrderItems": units, "totalOrderItemsB2B": 0, **extra_sales},
        "trafficByAsin": {"browserSessions": sessions // 2, "browserSessionsB2B": 0,
                          "mobileAppSessions": sessions - sessions // 2,
                          "mobileAppSessionsB2B": 0, "sessions": sessions, "sessionsB2B": 0,
                          "browserSessionPercentage": 0.12, "browserSessionPercentageB2B": 0.0,
                          "mobileAppSessionPercentage": 0.2, "mobileAppSessionPercentageB2B": 0.0,
                          "sessionPercentage": 0.45, "sessionPercentageB2B": 0.0,
                          "browserPageViews": sessions, "browserPageViewsB2B": 0,
                          "mobileAppPageViews": sessions, "mobileAppPageViewsB2B": 0,
                          "pageViews": sessions * 2, "pageViewsB2B": 0,
                          "browserPageViewsPercentage": 0.29,
                          "browserPageViewsPercentageB2B": 0.0,
                          "mobileAppPageViewsPercentage": 0.5,
                          "mobileAppPageViewsPercentageB2B": 0.0,
                          "pageViewsPercentage": 0.43, "pageViewsPercentageB2B": 0.0,
                          "buyBoxPercentage": 100.0, "buyBoxPercentageB2B": 0.0,
                          "unitSessionPercentage": 20.0, "unitSessionPercentageB2B": 0.0},
    }


def date_row(day: str, currency="USD"):
    return {
        "date": day,
        "salesByDate": {"orderedProductSales": money(1000.5, currency),
                        "orderedProductSalesB2B": money(50.25, currency),
                        "unitsOrdered": 40, "unitsOrderedB2B": 2, "totalOrderItems": 38,
                        "totalOrderItemsB2B": 2,
                        "averageSalesPerOrderItem": money(26.33, currency),
                        "averageSalesPerOrderItemB2B": money(25.13, currency),
                        "averageUnitsPerOrderItem": 1.05, "averageUnitsPerOrderItemB2B": 1.0,
                        "averageSellingPrice": money(25.01, currency),
                        "averageSellingPriceB2B": money(25.13, currency),
                        "unitsRefunded": 1, "refundRate": 2.5, "claimsGranted": 0,
                        "claimsAmount": money(0.0, currency),
                        "shippedProductSales": money(800.0, currency), "unitsShipped": 30,
                        "ordersShipped": 29},
        "trafficByDate": {"browserPageViews": 500, "browserPageViewsB2B": 5,
                          "mobileAppPageViews": 900, "mobileAppPageViewsB2B": 4,
                          "pageViews": 1400, "pageViewsB2B": 9, "browserSessions": 300,
                          "browserSessionsB2B": 3, "mobileAppSessions": 600,
                          "mobileAppSessionsB2B": 2, "sessions": 900, "sessionsB2B": 5,
                          "buyBoxPercentage": 99.3, "buyBoxPercentageB2B": 100.0,
                          "orderItemSessionPercentage": 4.2,
                          "orderItemSessionPercentageB2B": 40.0,
                          "unitSessionPercentage": 4.4, "unitSessionPercentageB2B": 40.0,
                          "averageOfferCount": 120, "averageParentItems": 60,
                          "feedbackReceived": 3, "negativeFeedbackReceived": 0,
                          "receivedNegativeFeedbackRate": 0.0},
    }


def report_doc(marketplace_id=US_ID, day="2026-11-16", rows=None, granularity="CHILD"):
    currency = CURRENCY.get(marketplace_id, "USD")
    if rows is None:
        rows = [asin_row("B000000001", "B0000000P1", currency=currency),
                asin_row("B000000002", "B0000000P1", sessions=4, units=0, sales=0.0,
                         currency=currency)]
    return {
        "reportSpecification": {
            "reportType": "GET_SALES_AND_TRAFFIC_REPORT",
            "reportOptions": {"dateGranularity": "DAY", "asinGranularity": granularity},
            "dataStartTime": day, "dataEndTime": day, "marketplaceIds": [marketplace_id]},
        "salesAndTrafficByDate": [date_row(day, currency)],
        "salesAndTrafficByAsin": copy.deepcopy(rows),
    }


# ── MySQL ────────────────────────────────────────────────────────────────────
def _db_env():
    host = os.environ.get("AST_TEST_DB_HOST")
    if not host:
        return None
    return dict(db_host=host, db_port=int(os.environ.get("AST_TEST_DB_PORT", "3306")),
                db_user=os.environ.get("AST_TEST_DB_USER", "root"),
                db_password=os.environ.get("AST_TEST_DB_PASSWORD", ""),
                db_name=os.environ.get("AST_TEST_DB_NAME", "ast_test"))


@pytest.fixture
def db_settings():
    env = _db_env()
    if env is None:
        pytest.skip("set AST_TEST_DB_HOST (and _PORT/_USER/_PASSWORD/_NAME) for MySQL tests")
    prefix = f"zz_ast_{uuid.uuid4().hex[:8]}"
    s = make_settings(table=prefix, **env)
    yield s
    conn = pymysql.connect(host=s.db_host, port=s.db_port, user=s.db_user,
                           password=s.db_password, database=s.db_name)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT table_name FROM information_schema.tables WHERE "
                        "table_schema = DATABASE() AND table_name LIKE %s", (prefix + "%",))
            for (name,) in cur.fetchall():
                assert name.startswith(prefix)
                cur.execute(f"DROP TABLE `{name}`")
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def db(db_settings):
    from amazon_sales_traffic.database.connection import connect
    conn = connect(db_settings)
    yield conn
    conn.close()


def query(conn, sql, args=()):
    with conn.cursor() as cur:
        cur.execute(sql, args)
        rows = cur.fetchall()
    conn.commit()
    return rows


D = dt.date
