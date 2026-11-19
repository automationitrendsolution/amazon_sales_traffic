"""The synchronisation run end to end with a fake Amazon and (for most tests) a real MySQL."""

from __future__ import annotations

import datetime as dt
import itertools

import pytest
from conftest import US_ID, make_settings, query, report_doc

from amazon_sales_traffic.api import catalog
from amazon_sales_traffic.api.sp_api_client import AuthError, QuotaExhausted
from amazon_sales_traffic.config import marketplaces as M
from amazon_sales_traffic.parsers import report_parser
from amazon_sales_traffic.services import marketplace_service
from amazon_sales_traffic.services import sales_traffic_service as svc
from amazon_sales_traffic.services.marketplace_service import Target
from amazon_sales_traffic.utils import retry


class FakeClient:
    def __init__(self, region):
        self.region = region
        self.retries = 0


class FakeAmazon:
    """Stands in for the Reports API. Behaviour per (marketplace code, day) is configurable."""

    def __init__(self):
        self.ids = itertools.count(1000)
        self.created: list[tuple[str, dt.date]] = []
        self.reports: dict[str, tuple[str, dt.date]] = {}
        self.status: dict[tuple[str, dt.date], str] = {}
        self.create_error: dict[str, Exception] = {}
        self.downloads = 0

    def api(self, client):
        fake = self

        class Api:
            def create_report(self, marketplace_id, day, granularity):
                code = M.BY_ID[marketplace_id].code
                if code in fake.create_error:
                    raise fake.create_error[code]
                rid = str(next(fake.ids))
                fake.created.append((code, day))
                fake.reports[rid] = (marketplace_id, day)
                return rid

            def wait(self, report_id, poll, timeout, on_status=None):
                mid, day = fake.reports[report_id]
                status = fake.status.get((M.BY_ID[mid].code, day), "DONE")
                if on_status:
                    on_status(status)
                return {"processingStatus": status, "reportDocumentId": f"doc-{report_id}"}

            def download(self, document_id, work_dir=None):
                fake.downloads += 1
                mid, day = fake.reports[document_id.removeprefix("doc-")]
                return report_parser.parse(report_doc(mid, day.isoformat()))
        return Api()


@pytest.fixture
def amazon(monkeypatch):
    fake = FakeAmazon()
    monkeypatch.setattr(svc, "ReportsApi", fake.api)
    monkeypatch.setattr(marketplace_service, "make_client",
                        lambda s, m: FakeClient(m.region))
    monkeypatch.setattr(catalog, "brands", lambda c, mid, asins: {
        a: {"brand": "EcoNour", "parent": None} for a in asins})
    return fake


def targets(monkeypatch, *codes, status="ready"):
    monkeypatch.setattr(marketplace_service, "resolve", lambda s, req=None: [
        Target(M.BY_CODE[c], status) for c in codes])


def fixed_yesterday(monkeypatch, day=dt.date(2026, 11, 17)):
    monkeypatch.setattr(svc, "local_yesterday", lambda m: day)


# ── planning (no database) ───────────────────────────────────────────────────
def test_plan_ranges(monkeypatch):
    fixed_yesterday(monkeypatch)
    s = make_settings(lookback_days=3, historical_days=730)
    us = M.BY_CODE["US"]
    assert svc.SyncRunner(s, "sync").plan_range(us) == (dt.date(2026, 11, 15),
                                                        dt.date(2026, 11, 17))
    start, end = svc.SyncRunner(s, "historical").plan_range(us)
    assert end == dt.date(2026, 11, 17) and (end - start).days == 728
    # never older than Amazon keeps, never today or later
    r = svc.SyncRunner(s, "range", start=dt.date(2020, 1, 1), end=dt.date(2030, 1, 1))
    start, end = r.plan_range(us)
    assert end == dt.date(2026, 11, 17) and (end - start).days == 728


def test_year_ranges_are_clamped_to_what_amazon_keeps(monkeypatch):
    from amazon_sales_traffic.utils.validators import ValidationError, parse_years
    assert parse_years("2025") == (dt.date(2025, 1, 1), dt.date(2025, 12, 31))
    assert parse_years("2024-2026") == (dt.date(2024, 1, 1), dt.date(2026, 12, 31))
    assert parse_years("2026,2024") == (dt.date(2024, 1, 1), dt.date(2026, 12, 31))
    for bad in ("", "25", "2025-01", "abc"):
        with pytest.raises(ValidationError):
            parse_years(bad)
    fixed_yesterday(monkeypatch)
    s, us = make_settings(), M.BY_CODE["US"]
    start, end = svc.SyncRunner(s, "range", start=dt.date(2024, 1, 1),
                                end=dt.date(2026, 12, 31)).plan_range(us)
    assert (start, end) == (dt.date(2024, 11, 19), dt.date(2026, 11, 17))
    # a year entirely older than two years plans nothing
    r = svc.SyncRunner(s, "historical", start=dt.date(2023, 1, 1), end=dt.date(2023, 12, 31))
    r.stats["US"] = svc.MarketStats(us)
    assert r.plan(None, us) == []


def test_sync_days_override(monkeypatch):
    import dataclasses
    fixed_yesterday(monkeypatch)
    s = dataclasses.replace(make_settings(lookback_days=14), lookback_days=7)
    assert svc.SyncRunner(s, "sync").plan_range(M.BY_CODE["US"]) == (dt.date(2026, 11, 11),
                                                                     dt.date(2026, 11, 17))


def test_cli_rejects_conflicting_date_arguments():
    from amazon_sales_traffic import cli
    for argv in (["--year", "2025", "--start-date", "2025-01-01"], ["--days", "7"],
                 ["--sync", "--days", "7", "--year", "2025"], ["--sync", "--days", "0"],
                 ["--year", "20x5"]):
        with pytest.raises(SystemExit) as exc:
            cli.main(argv)
        assert exc.value.code == 2


def test_plan_without_database_is_newest_first(monkeypatch):
    fixed_yesterday(monkeypatch)
    r = svc.SyncRunner(make_settings(lookback_days=3), "sync")
    r.stats["US"] = svc.MarketStats(M.BY_CODE["US"])
    assert [i.day.day for i in r.plan(None, M.BY_CODE["US"])] == [17, 16, 15]


def test_dry_run_without_database_writes_nothing(monkeypatch, amazon):
    fixed_yesterday(monkeypatch)
    targets(monkeypatch, "US", "UK")
    s = make_settings(db_host="127.0.0.1", db_port=1, db_user="x", db_name="x", lookback_days=2)
    code = svc.SyncRunner(s, "sync", dry_run=True).run()
    assert code == svc.EXIT_OK
    assert len(amazon.created) == 4 and amazon.downloads == 4


# ── full runs on MySQL ───────────────────────────────────────────────────────
@pytest.mark.mysql
def test_sync_loads_every_marketplace_and_records_history(monkeypatch, amazon, db_settings, db):
    fixed_yesterday(monkeypatch)
    targets(monkeypatch, "US", "UK")
    s = db_settings
    s.lookback_days = 2
    runner = svc.SyncRunner(s, "sync")
    assert runner.run() == svc.EXIT_OK
    rows = query(db, f"SELECT marketplace, Date, COUNT(*), MIN(brandname), MIN(currency_code) "
                     f"FROM `{s.table}` GROUP BY 1, 2 ORDER BY 1, 2")
    assert rows == (("UK", dt.date(2026, 11, 16), 2, "EcoNour", "GBP"),
                    ("UK", dt.date(2026, 11, 17), 2, "EcoNour", "GBP"),
                    ("US", dt.date(2026, 11, 16), 2, "EcoNour", "USD"),
                    ("US", dt.date(2026, 11, 17), 2, "EcoNour", "USD"))
    assert {c: (st.final_status(), st.records_inserted) for c, st in runner.stats.items()} == \
        {"US": ("SUCCESS", 4), "UK": ("SUCCESS", 4)}

    # A second sync within the reuse window does not ask Amazon again...
    amazon.created.clear()
    assert svc.SyncRunner(s, "sync").run() == svc.EXIT_OK
    assert amazon.created == []
    # ...unless forced.
    assert svc.SyncRunner(s, "sync", force=True).run() == svc.EXIT_OK
    assert len(amazon.created) == 4


@pytest.mark.mysql
def test_one_marketplace_failing_does_not_stop_the_others(monkeypatch, amazon, db_settings, db):
    fixed_yesterday(monkeypatch)
    targets(monkeypatch, "US", "CA", "UK")
    amazon.status[("CA", dt.date(2026, 11, 17))] = "FATAL"
    amazon.status[("US", dt.date(2026, 11, 17))] = "CANCELLED"          # no data that day
    amazon.create_error["UK"] = AuthError("token refused", status=403)
    s = db_settings
    s.lookback_days = 2
    runner = svc.SyncRunner(s, "sync")
    code = runner.run()
    assert code == svc.EXIT_AUTH                       # auth problems outrank day failures
    st = runner.stats
    assert st["US"].final_status() == "SUCCESS" and st["US"].days_no_data == 1
    assert st["CA"].final_status() == "PARTIAL" and st["CA"].days_loaded == 1
    assert st["UK"].auth_failed
    loaded = query(db, f"SELECT marketplace, COUNT(DISTINCT Date) FROM `{s.table}` "
                       f"GROUP BY 1 ORDER BY 1")
    assert loaded == (("CA", 1), ("US", 1))                 # CA 17th failed, US 17th no data
    assert dt.date(2026, 11, 17) in svc.NoDataDays(s.state_file).get("US")
    assert dt.date(2026, 11, 17) not in svc.NoDataDays(s.state_file).get("CA")


@pytest.mark.mysql
def test_quota_exhaustion_stops_the_region_cleanly(monkeypatch, amazon, db_settings, db):
    fixed_yesterday(monkeypatch)
    targets(monkeypatch, "US", "UK")
    amazon.create_error["US"] = QuotaExhausted("still throttled", status=429)
    s = db_settings
    s.lookback_days = 2
    runner = svc.SyncRunner(s, "sync")
    assert runner.run() == svc.EXIT_FAILED
    assert runner.stats["US"].stopped == "quota"
    assert runner.stats["UK"].final_status() == "SUCCESS"     # other region unaffected


@pytest.mark.mysql
def test_historical_fills_only_gaps_and_skips_no_data_days(monkeypatch, amazon, db_settings, db):
    fixed_yesterday(monkeypatch)
    targets(monkeypatch, "US")
    s = db_settings
    s.historical_days = 4
    s.lookback_days = 2
    amazon.status[("US", dt.date(2026, 11, 14))] = "CANCELLED"     # Amazon: no data that day
    assert svc.SyncRunner(s, "sync").run() == svc.EXIT_OK          # loads 16th, 17th
    amazon.created.clear()
    assert svc.SyncRunner(s, "historical").run() == svc.EXIT_OK
    assert sorted(d.day for _, d in amazon.created) == [14, 15]     # only the gaps
    # Next backfill: 14th is known to have no data, 15-17 are in the table: nothing to ask.
    amazon.created.clear()
    runner = svc.SyncRunner(s, "historical")
    assert runner.run() == svc.EXIT_OK
    assert amazon.created == [] and runner.stats["US"].days_skipped == 4
    # A sync within the freshness window does not refetch either; --force does.
    assert svc.SyncRunner(s, "sync").run() == svc.EXIT_OK and amazon.created == []
    assert svc.SyncRunner(s, "historical", force=True).run() == svc.EXIT_OK
    assert len(amazon.created) == 4


@pytest.mark.mysql
def test_weekly_refetch_and_year_runs_upsert_without_duplicates(monkeypatch, amazon,
                                                                 db_settings, db):
    fixed_yesterday(monkeypatch)
    targets(monkeypatch, "US")
    s = db_settings
    s.lookback_days, s.report_reuse_hours = 7, 0       # every run really re-fetches
    assert svc.SyncRunner(s, "sync").run() == svc.EXIT_OK
    count = f"SELECT COUNT(*), COUNT(DISTINCT Date) FROM `{s.table}`"
    assert query(db, count) == ((14, 7),)              # 2 ASINs x 7 days
    # Next "Sunday": the same 7 days again, then a whole year over the same days.
    assert svc.SyncRunner(s, "sync").run() == svc.EXIT_OK
    r = svc.SyncRunner(s, "range", start=dt.date(2026, 11, 8), end=dt.date(2026, 12, 31))
    assert r.run() == svc.EXIT_OK
    assert r.stats["US"].records_inserted == 6         # only the 3 new days (8th-10th)
    assert query(db, count) == ((20, 10),)
    assert query(db, f"SELECT COUNT(*) FROM (SELECT 1 FROM `{s.table}` GROUP BY marketplace, "
                     f"Date, asin_granularity, row_key HAVING COUNT(*) > 1) d") == ((0,),)


@pytest.mark.mysql
def test_time_budget_stops_without_error(monkeypatch, amazon, db_settings, db):
    fixed_yesterday(monkeypatch)
    targets(monkeypatch, "US")
    s = db_settings
    s.lookback_days = 3
    runner = svc.SyncRunner(s, "sync", max_minutes=1)
    runner.deadline = dt.datetime.now() - dt.timedelta(seconds=1)   # already spent
    assert runner.run() == svc.EXIT_OK
    assert runner.stats["US"].final_status() == "INCOMPLETE"
    assert amazon.created == []


@pytest.mark.mysql
def test_shutdown_request_interrupts_and_keeps_progress(monkeypatch, amazon, db_settings, db):
    fixed_yesterday(monkeypatch)
    targets(monkeypatch, "US")
    s = db_settings
    s.lookback_days = 3
    original = amazon.api

    def api(client):
        inner = original(client)

        class Api:
            def create_report(self, *a):
                return inner.create_report(*a)

            def wait(self, *a, **k):
                retry.STOP.set()                     # SIGTERM arrives while waiting
                retry.check_stop()

            def download(self, *a, **k):
                return inner.download(*a, **k)
        return Api()
    monkeypatch.setattr(svc, "ReportsApi", api)
    runner = svc.SyncRunner(s, "sync")
    assert runner.run() == svc.EXIT_INTERRUPTED
    assert runner.stats["US"].final_status() == "INTERRUPTED"
    assert query(db, f"SELECT COUNT(*) FROM `{s.table}`") == ((0,),)   # no half-loaded day
