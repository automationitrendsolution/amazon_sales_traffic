"""The synchronisation run: plan days, fetch reports per region in parallel, load atomically.

Unit of work: one marketplace-day = one Sales & Traffic report (Amazon aggregates the per-ASIN
section over the whole requested range, so a daily table needs a report per day).

Parallelism: one worker thread per SP-API region (NA / EU / FE). The Reports quotas
(createReport, getReportDocument: 1/minute, burst 15) are per seller account and app, and each
region is a separate seller account - so regions run side by side while each region's
marketplaces share their region's quota sequentially. Within a region up to
AMAZON_SALES_TRAFFIC_REPORTS_IN_FLIGHT reports are requested before waiting on them, which uses
the burst instead of waiting a minute between every request.

Isolation: a failure is recorded against its marketplace-day and the worker moves on; an
authorisation failure skips the rest of that marketplace; an exhausted quota stops that region
cleanly (the days left are picked up next run). One region never stops another.

Atomicity: a day's rows commit in one transaction - a run killed mid-way leaves every day
either fully loaded or untouched.

Everything is stored in the one table `amazon_sales_traffic`; the table itself answers "was this
day loaded, and when?" (its rows and `updated_at`). Days Amazon had no data for leave no rows,
so they are remembered in a small local file (Settings.state_file) to keep backfills from
asking for them again. Run history goes to the dated log file.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import threading
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

from ..api.reports import ReportsApi
from ..api.sp_api_client import ApiError, AuthError, QuotaExhausted, SpApiClient
from ..config import marketplaces as M
from ..config.settings import MAX_HISTORY_DAYS, Settings
from ..database import repository as repo
from ..database.connection import (DatabaseError, connect, is_connection_lost, reconnect, revive,
                                   run_in_transaction)
from ..database.models import Mapping
from ..parsers import normalizer as N
from ..parsers.report_parser import ParsedReport, ReportFormatError
from ..utils import console_ui as ui
from ..utils.logger import Lane, NullConsole, get_logger
from ..utils.retry import STOP, Interrupted
from . import marketplace_service
from .brand_mapping_service import BrandResolver
from .schema_evolution_service import SchemaEvolution

log = get_logger("sync")

EXIT_OK, EXIT_FAILED, EXIT_CONFIG, EXIT_AUTH, EXIT_INTERRUPTED = 0, 1, 2, 3, 130

FACT_KEY = ("marketplace", "Date", "asin_granularity", "row_key")
FACT_BASE = ("marketplace", "marketplace_id", "brandname", "Date", "Parent_ASIN", "Child_ASIN",
             "SKU", "asin_granularity", "row_key", "currency_code", "extra_json", "report_id")
FACT_REPLACE = ("marketplace_id", "Parent_ASIN", "Child_ASIN", "SKU", "extra_json", "report_id")


@dataclass
class WorkItem:
    market: M.Marketplace
    day: dt.date
    report_id: str | None = None
    failed: bool = False


@dataclass
class MarketStats:
    market: M.Marketplace
    status: str = "PENDING"
    detail: str = ""
    date_from: dt.date | None = None
    date_to: dt.date | None = None
    days_planned: int = 0
    days_skipped: int = 0
    days_loaded: int = 0
    days_no_data: int = 0
    days_failed: int = 0
    reports_requested: int = 0
    report_ids: list[str] = field(default_factory=list)
    records_fetched: int = 0
    records_inserted: int = 0
    records_updated: int = 0
    records_unchanged: int = 0
    records_skipped: int = 0
    new_columns: list[str] = field(default_factory=list)
    schema_changes: int = 0
    api_retries: int = 0
    api_failures: int = 0
    db_failures: int = 0
    errors: list[str] = field(default_factory=list)
    auth_failed: bool = False
    stopped: str = ""                   # quota | interrupted | auth

    def final_status(self) -> str:
        if self.status in ("SKIPPED", "DRY_RUN"):
            return self.status
        if self.stopped == "interrupted":
            return "INTERRUPTED"
        if self.stopped == "time budget" and not self.days_failed:
            return "INCOMPLETE"                 # planned stop, continued next run - not an error
        bad = self.days_failed or self.stopped
        good = self.days_loaded + self.days_no_data
        if not bad:
            return "SUCCESS"
        return "PARTIAL" if good else "FAILED"

def local_yesterday(market: M.Marketplace) -> dt.date:
    return dt.datetime.now(ZoneInfo(market.timezone)).date() - dt.timedelta(days=1)


class NoDataDays:
    """{marketplace: {day: when Amazon said 'no data'}} in a small JSON file (thread-safe)."""

    def __init__(self, path) -> None:
        self.path = path
        self._lock = threading.Lock()
        try:
            self.data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.data = {}

    def get(self, market: str) -> dict[dt.date, dt.datetime]:
        out = {}
        for day, at in (self.data.get(market) or {}).items():
            try:
                out[dt.date.fromisoformat(day)] = dt.datetime.fromisoformat(at)
            except ValueError:
                continue
        return out

    def add(self, market: str, day: dt.date) -> None:
        with self._lock:
            self.data.setdefault(market, {})[day.isoformat()] = repo.utcnow().isoformat()
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps(self.data, indent=1, sort_keys=True), encoding="utf-8")
                tmp.replace(self.path)
            except OSError as exc:
                log.warning("could not record no-data day in %s: %s", self.path, exc)

    def discard(self, market: str, day: dt.date) -> None:
        with self._lock:
            if self.data.get(market, {}).pop(day.isoformat(), None) is not None:
                try:
                    self.path.write_text(json.dumps(self.data, indent=1, sort_keys=True),
                                         encoding="utf-8")
                except OSError:
                    pass


class SyncRunner:
    def __init__(self, settings: Settings, mode: str, *, markets: tuple[str, ...] | None = None,
                 start: dt.date | None = None, end: dt.date | None = None,
                 dry_run: bool = False, force: bool = False, resume: bool = False,
                 console=None, max_minutes: int | None = None) -> None:
        if mode not in ("sync", "historical", "range"):
            raise ValueError(mode)
        self.s = settings
        self.mode = mode
        self.markets = markets
        self.start, self.end = start, end
        self.dry_run, self.force, self.resume = dry_run, force, resume
        self.console = console or NullConsole()
        self.execution_id = str(uuid.uuid4())
        self.started = repo.utcnow()
        self.stats: dict[str, MarketStats] = {}
        self.evolution = SchemaEvolution(settings, self.execution_id, dry_run)
        self._db_ok = True
        self._local = threading.local()          # each region worker's own DB connection
        # Time budget: no new report is requested after this; days left wait for the next run.
        self.deadline = (dt.datetime.now() + dt.timedelta(minutes=max_minutes)
                         if max_minutes else None)
        self.no_data = NoDataDays(settings.state_file)

    # ── planning ─────────────────────────────────────────────────────────────
    def plan_range(self, market: M.Marketplace) -> tuple[dt.date, dt.date]:
        latest = local_yesterday(market)
        earliest = latest - dt.timedelta(days=MAX_HISTORY_DAYS - 2)
        end = self.end or latest
        if self.mode == "sync" and not self.start:
            start = end - dt.timedelta(days=self.s.lookback_days - 1)
        elif self.mode == "historical" and not self.start:
            start = latest - dt.timedelta(days=self.s.historical_days - 1)
        else:
            start = self.start or end
        if end > latest:
            log.info("%s: end date %s moved to %s - Amazon has no complete data for later days",
                     market.code, end, latest)
            end = latest
        if end < earliest:
            log.warning("%s: %s → %s is older than Amazon keeps Sales & Traffic data (two years: "
                        "earliest day %s) - nothing to fetch", market.code, start, end, earliest)
            return earliest, end                # start > end: empty plan
        if start < earliest:
            log.warning("%s: start date %s moved to %s - Amazon cancels Sales & Traffic reports "
                        "that start more than two years back", market.code, start, earliest)
            start = earliest
        return start, end

    def plan(self, conn, market: M.Marketplace) -> list[WorkItem]:
        start, end = self.plan_range(market)
        st = self.stats[market.code]
        st.date_from, st.date_to = start, end
        if start > end:
            return []
        # When each day was last loaded: from the table itself (+ days Amazon had no data for).
        loaded: dict[dt.date, dt.datetime] = {}
        if conn is not None:
            try:
                with conn.cursor() as cur:
                    loaded = repo.loaded_days(cur, self.s.tables["facts"], market.code,
                                              self.s.asin_granularity, start, end)
                conn.commit()
            except Exception as exc:  # noqa: BLE001 - dry run on a fresh database
                log.debug("table not readable yet: %s", exc)
        for day, at in self.no_data.get(market.code).items():
            loaded.setdefault(day, at)
        fresh_after = self.started - dt.timedelta(hours=self.s.report_reuse_hours)
        skip_loaded = (self.mode == "historical" or self.resume) and not self.force
        items = []
        day = end
        while day >= start:                     # newest first: the most useful days land first
            at = loaded.get(day)
            recent = bool(at and at >= fresh_after)
            if not self.force and at and (skip_loaded or recent):
                st.days_skipped += 1
            else:
                items.append(WorkItem(market, day))
            day -= dt.timedelta(days=1)
        st.days_planned = len(items)
        return items

    # ── run ──────────────────────────────────────────────────────────────────
    def run(self) -> int:
        log.info("execution %s · mode %s · granularity %s%s", self.execution_id, self.mode,
                 self.s.asin_granularity, " · DRY RUN (nothing is written)" if self.dry_run else "")
        targets = marketplace_service.resolve(self.s, self.markets)
        runnable = []
        for t in targets:
            st = self.stats[t.market.code] = MarketStats(t.market, detail=t.detail)
            if t.runnable:
                runnable.append(t)
                if t.status == "unverified":
                    log.warning("%s: %s", t.market.code, t.detail)
            elif t.status == "auth_failed":
                st.status, st.auth_failed = "FAILED", True
                st.errors.append(t.detail)
                log.error("%s skipped: %s", t.market.code, t.detail)
            elif t.status != "not_requested":
                st.status = "SKIPPED"
                log.info("%s skipped: %s", t.market.code, t.detail)
        self.stats = {k: v for k, v in self.stats.items()
                      if any(t.market.code == k and t.status != "not_requested" for t in targets)}
        if not runnable:
            log.error("no accessible marketplace to synchronise")
            return EXIT_AUTH if any(s.auth_failed for s in self.stats.values()) else EXIT_FAILED

        conn = self._main_connection()
        if conn is None and not self.dry_run:
            return EXIT_FAILED
        try:
            if not self.dry_run:
                self.evolution.prepare(conn)
            elif conn is not None:
                self.evolution.load(conn)

            plans: dict[str, list[WorkItem]] = defaultdict(list)
            for t in runnable:
                items = self.plan(conn, t.market)
                st = self.stats[t.market.code]
                log.info("%s: %s → %s, %d day(s) to fetch%s", t.market.code, st.date_from,
                         st.date_to, len(items),
                         f", {st.days_skipped} already loaded" if st.days_skipped else "")
                plans[t.market.region].extend(items)
            self._header(runnable, plans)

            workers = []
            for region, items in plans.items():
                lane = self.console.lane(region.upper(), total=len(items))
                for t in runnable:
                    if t.market.region == region:
                        lane.add_market(t.market.code,
                                        sum(1 for i in items if i.market is t.market))
                if not items:
                    lane.finish("ok", "nothing to fetch")
                    continue
                w = threading.Thread(target=self._region_worker, args=(region, items, lane),
                                     name=region.upper(), daemon=True)
                workers.append(w)
                w.start()
            while any(w.is_alive() for w in workers):
                for w in workers:
                    w.join(timeout=0.5)

            if not self.dry_run and conn is not None:
                self._backfill_brands(conn)
            return self._finish(conn)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass

    def _main_connection(self):
        try:
            return connect(self.s)
        except DatabaseError as exc:
            if self.dry_run:
                log.warning("database not reachable (%s) - dry run continues with the builtin "
                            "field mapping", exc)
                self._db_ok = False
                return None
            log.error("%s", exc)
            return None

    # ── region worker ────────────────────────────────────────────────────────
    def _region_worker(self, region: str, items: list[WorkItem], lane: Lane) -> None:
        conn = None
        clients: dict[str, SpApiClient] = {}
        brands: dict[str, BrandResolver] = {}
        try:
            if self._db_ok:
                conn = connect(self.s)
            self._local.conn = conn
            batch_size = self.s.reports_in_flight
            pending = list(items)
            while pending:
                if self.deadline and dt.datetime.now() >= self.deadline:
                    for item in pending:
                        st = self.stats[item.market.code]
                        st.stopped = st.stopped or "time budget"
                    log.info("%s: time budget reached - %d day(s) left for the next run",
                             region.upper(), len(pending))
                    break
                batch, pending = pending[:batch_size], pending[batch_size:]
                live = [i for i in batch if not self.stats[i.market.code].stopped]
                self._request(live, clients, lane)
                for item in live:
                    st = self.stats[item.market.code]
                    if st.stopped or not item.report_id:
                        continue
                    client = clients[item.market.code]
                    if item.market.code not in brands:
                        brands[item.market.code] = BrandResolver(self.s, client, item.market,
                                                                 self.dry_run)
                    self._fetch_and_load(conn, item, client, brands[item.market.code], lane)
                if any(self.stats[i.market.code].stopped == "quota" for i in batch):
                    # The region's quota is spent: leave the rest for the next run.
                    for item in pending:
                        st = self.stats[item.market.code]
                        st.stopped = st.stopped or "quota"
                    break
            states = [self.stats[i.market.code] for i in items]
            failed = any(s.days_failed or (s.stopped and s.stopped != "time budget")
                         for s in states)
            lane.finish("failed" if failed else "ok",
                        "stopped: " + ",".join(sorted({s.stopped for s in states if s.stopped}))
                        if any(s.stopped for s in states) else "finished")
        except Interrupted:
            for item in items:
                self.stats[item.market.code].stopped = "interrupted"
            lane.finish("failed", "interrupted")
        except DatabaseError as exc:
            log.error("%s worker: %s", region.upper(), exc)
            for item in items:
                st = self.stats[item.market.code]
                st.db_failures += 1
                st.stopped = st.stopped or "database"
                st.errors.append(str(exc))
            lane.finish("failed", "database unavailable")
        except Exception as exc:  # noqa: BLE001 - a region must never take the run down
            log.exception("%s worker crashed: %s", region.upper(), exc)
            for item in items:
                st = self.stats[item.market.code]
                st.stopped = st.stopped or "error"
                st.errors.append(f"worker crashed: {exc}")
            lane.finish("failed", "crashed")
        finally:
            self._local.conn = None
            for code, c in clients.items():
                self.stats[code].api_retries += c.retries
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass

    def _request(self, batch: list[WorkItem], clients: dict, lane: Lane) -> None:
        for item in batch:
            code = item.market.code
            st = self.stats[code]
            if code not in clients:
                clients[code] = marketplace_service.make_client(self.s, item.market)
            if item.report_id or st.stopped:
                continue
            lane.update("requesting report", f"{code} {item.day}")
            try:
                item.report_id = ReportsApi(clients[code]).create_report(
                    item.market.marketplace_id, item.day, self.s.asin_granularity)
            except QuotaExhausted as exc:
                st.stopped = "quota"
                st.errors.append(f"{item.day}: {exc}")
                log.warning("%s: createReport quota still exhausted after %d attempts - stopping "
                            "this region; the remaining days are fetched next run", code,
                            self.s.retry_count)
                return
            except AuthError as exc:
                self._auth_failure(st, exc)
                continue
            except ApiError as exc:
                self._day_failed(item, st, f"createReport: {exc}", lane)
                continue
            st.reports_requested += 1
            st.report_ids.append(item.report_id)
            log.info("%s %s: report %s requested", code, item.day, item.report_id)

    def _fetch_and_load(self, conn, item: WorkItem, client: SpApiClient, brands: BrandResolver,
                        lane: Lane) -> None:
        code = item.market.code
        st = self.stats[code]
        target = f"{code} {item.day}"
        api = ReportsApi(client)
        try:
            lane.update("waiting for Amazon", target)
            report = api.wait(item.report_id, self.s.poll_seconds, self.s.report_timeout_minutes,
                              on_status=lambda s: lane.update(f"Amazon: {s.lower()}", target))
            status = report.get("processingStatus")
            if status == "CANCELLED":
                # Amazon cancels instead of building an empty report (no data for the day).
                st.days_no_data += 1
                lane.advance(0, market=code)
                log.info("%s: report %s CANCELLED by Amazon - no data for that day", target,
                         item.report_id)
                if not self.dry_run:
                    self.no_data.add(code, item.day)
                return
            if status != "DONE":
                raise ApiError(f"report {item.report_id} ended {status}")
            lane.update("downloading", target)
            parsed = api.download(report["reportDocumentId"])
            self._load_with_reconnect(conn, parsed, item, brands, lane)
        except (Interrupted, KeyboardInterrupt):
            raise
        except AuthError as exc:
            self._auth_failure(st, exc)
            lane.advance(0, ok=False, market=code)
        except QuotaExhausted as exc:
            st.stopped = "quota"
            self._day_failed(item, st, f"{exc}", lane)
        except (ApiError, ReportFormatError) as exc:
            st.api_failures += 1
            self._day_failed(item, st, str(exc), lane)
        except DatabaseError:
            raise
        except Exception as exc:  # noqa: BLE001 - database or unexpected: isolate the day
            st.db_failures += 1
            log.exception("%s: load failed", target)
            self._day_failed(item, st, f"{type(exc).__name__}: {exc}", lane)

    def _load_with_reconnect(self, conn, parsed: ParsedReport, item: WorkItem,
                             brands: BrandResolver, lane: Lane, attempts: int = 3) -> None:
        """Load one day; if the MySQL connection died (network blip, server restart, idle
        timeout during a long report wait) reconnect and load the day again instead of
        letting one dead socket fail every remaining day of the run."""
        if conn is None:
            self.load_report(conn, parsed, item, brands, lane)
            return
        target = f"{item.market.code} {item.day}"
        for attempt in range(1, attempts + 1):
            try:
                revive(conn)
                self.load_report(conn, parsed, item, brands, lane)
                return
            except Exception as exc:  # noqa: BLE001 - only connection loss is retried
                if not is_connection_lost(exc) or attempt == attempts:
                    raise
                log.warning("%s: MySQL connection lost (%s: %s) - reconnecting, attempt %d/%d",
                            target, type(exc).__name__, exc, attempt, attempts - 1)
                with contextlib.suppress(Exception):
                    conn.rollback()
                try:
                    reconnect(conn)
                except Exception as rexc:  # noqa: BLE001 - server still down: try again
                    log.warning("%s: reconnect failed: %s", target, rexc)
                    time.sleep(min(30 * attempt, 120))

    # ── loading (also used by --file) ────────────────────────────────────────
    def load_report(self, conn, parsed: ParsedReport, item: WorkItem,
                    brands: BrandResolver | None, lane: Lane | None = None) -> dict:
        code = item.market.code
        st = self.stats.setdefault(code, MarketStats(item.market))
        target = f"{code} {item.day}"
        self._validate(parsed, item)
        if lane:
            lane.update("checking fields", target)
        summary = self.evolution.apply(conn, parsed, code)
        self._report_schema(target, summary, st)

        if brands is not None:
            if lane:
                lane.update("brand lookup", target)
            brands.resolve(conn, [(row.identity.get("childAsin"), row.identity.get("parentAsin"))
                                  for row in parsed.sections["asin"]])

        facts, skipped = self.build_fact_rows(parsed, item, brands)
        st.records_fetched += len(facts) + skipped
        st.records_skipped += skipped
        result = {"rows": len(facts), "inserted": 0, "updated": 0, "unchanged": 0,
                  "skipped": skipped}
        if self.dry_run or conn is None:
            st.days_loaded += 1
            if lane:
                lane.advance(len(facts), market=code)
            log.info("%s: %d ASIN rows parsed (dry run, not written)", target, len(facts))
            return result

        if lane:
            lane.update(f"saving {len(facts):,} rows", target)
        fact_cols = list(FACT_BASE) + sorted({m.normalized_column for m in
                                              self.evolution.active().values()})
        facts_table = self.s.tables["facts"]
        where = {"marketplace": code, "Date": item.day, "asin_granularity": self.s.asin_granularity}

        def work(cur):
            before = repo.count_rows(cur, facts_table, where)
            affected = repo.upsert(cur, facts_table, facts, fact_cols, FACT_KEY, FACT_REPLACE,
                                   self.s.batch_size)
            after = repo.count_rows(cur, facts_table, where)
            return before, after, affected

        before, after, affected = run_in_transaction(conn, work)
        self.no_data.discard(code, item.day)
        inserted = after - before
        updated = max(0, (affected - inserted) // 2)
        unchanged = max(0, len(facts) - inserted - updated)
        st.days_loaded += 1
        st.records_inserted += inserted
        st.records_updated += updated
        st.records_unchanged += unchanged
        result.update(inserted=inserted, updated=updated, unchanged=unchanged)
        if lane:
            lane.advance(len(facts), market=code)
        log.info("%s: %d rows · %d new · %d updated · %d unchanged%s · report %s", target,
                 len(facts), inserted, updated, unchanged,
                 f" · {skipped} skipped" if skipped else "", item.report_id)
        return result

    def _validate(self, parsed: ParsedReport, item: WorkItem) -> None:
        ids = parsed.marketplace_ids
        if ids and item.market.marketplace_id not in ids:
            raise ReportFormatError(f"report is for {ids}, expected "
                                    f"{item.market.marketplace_id}")
        spec_start = str(parsed.specification.get("dataStartTime") or "")[:10]
        if spec_start and spec_start != item.day.isoformat():
            raise ReportFormatError(f"report starts {spec_start}, expected {item.day}")
        gran = (parsed.specification.get("reportOptions") or {}).get("asinGranularity")
        if gran and gran != self.s.asin_granularity:
            raise ReportFormatError(f"report granularity {gran}, expected "
                                    f"{self.s.asin_granularity}")
        if parsed.unknown_sections:
            log.warning("%s %s: report has sections this job does not store yet: %s (ignored)",
                        item.market.code, item.day, ", ".join(parsed.unknown_sections))

    def _report_schema(self, target: str, summary: dict, st: MarketStats) -> None:
        verb = "would get" if self.dry_run else "stored in"
        for col in summary["new_columns"]:
            log.warning("%s: NEW Amazon field %s new column %s", target, verb, col)
        for line in summary["review"]:
            log.warning("%s: field held for review (kept in extra_json) - %s", target, line)
        for line in summary["widened"]:
            log.warning("%s: column widened %s", target, line)
        for line in summary["conflicts"]:
            log.warning("%s: field changed type - %s (values kept in extra_json)", target, line)
        if summary["missing"]:
            log.info("%s: %d mapped field(s) absent from this report: %s", target,
                     len(summary["missing"]), ", ".join(summary["missing"][:8]))
        st.new_columns += [c for c in summary["new_columns"] if c not in st.new_columns]
        st.schema_changes += summary["schema_changes"]

    # ── row building ─────────────────────────────────────────────────────────
    def _metrics(self, fields: dict, active: dict[str, Mapping]) -> tuple[dict, dict, str | None]:
        values, extra, invalid = {}, {}, {}
        currency = None
        for path, raw in fields.items():
            m = active.get(path)
            if m is None:
                extra[path] = raw
                continue
            value, ok = N.coerce(raw, m.data_type)
            if ok:
                values[m.normalized_column] = value
            else:
                invalid[path] = raw
            currency = currency or N.currency_of(raw)
        if invalid:
            extra["_invalid"] = invalid
        return values, extra, currency

    def build_fact_rows(self, parsed: ParsedReport, item: WorkItem,
                        brands: BrandResolver | None) -> tuple[list[dict], int]:
        active = self.evolution.active()
        gran = self.s.asin_granularity
        rows: dict[str, dict] = {}
        skipped = 0
        for row in parsed.sections["asin"]:
            child = _clean(row.identity.get("childAsin"))
            parent = _clean(row.identity.get("parentAsin"))
            sku = _clean(row.identity.get("sku"), 255)
            key = {"CHILD": child, "SKU": f"{child}|{sku}" if child and sku else None,
                   "PARENT": parent}[gran]
            if not key:
                skipped += 1
                log.warning("%s %s: row without %s identifiers skipped: %s", item.market.code,
                            item.day, gran, row.identity)
                continue
            values, extra, currency = self._metrics(row.fields, active)
            record = {
                "marketplace": item.market.code, "marketplace_id": item.market.marketplace_id,
                "brandname": brands.brand_for(child, parent) if brands else None,
                "Date": item.day, "Parent_ASIN": parent, "Child_ASIN": child, "SKU": sku,
                "asin_granularity": gran, "row_key": key,
                "currency_code": currency or item.market.currency,
                "extra_json": repo.to_json(extra), "report_id": item.report_id, **values,
            }
            if key in rows:
                skipped += 1
                log.warning("%s %s: duplicate row for %s in the report - last one kept",
                            item.market.code, item.day, key)
            rows[key] = record
        return list(rows.values()), skipped

    def _day_failed(self, item: WorkItem, st: MarketStats, error: str, lane: Lane) -> None:
        item.failed = True
        st.days_failed += 1
        st.errors.append(f"{item.day}: {error}")
        lane.advance(0, ok=False, market=item.market.code)
        log.error("%s %s: FAILED - %s", item.market.code, item.day, error)

    def _auth_failure(self, st: MarketStats, exc: Exception) -> None:
        if not st.auth_failed:
            log.error("%s: authorisation refused - skipping this marketplace: %s",
                      st.market.code, exc)
        st.auth_failed = True
        st.stopped = "auth"
        st.errors.append(str(exc))

    def _backfill_brands(self, conn) -> None:
        for code, st in self.stats.items():
            if st.days_loaded == 0:
                continue
            try:
                n = run_in_transaction(conn, lambda cur: repo.backfill_brands(
                    cur, self.s.tables["facts"], code))
                if n:
                    log.info("%s: brandname filled on %d older rows", code, n)
            except Exception as exc:  # noqa: BLE001
                log.warning("%s: brand backfill skipped: %s", code, exc)

    def _finish(self, conn) -> int:
        finished = repo.utcnow()
        interrupted = STOP.is_set()
        for st in self.stats.values():
            if interrupted and st.status not in ("SKIPPED",) and st.final_status() != "SUCCESS":
                st.stopped = st.stopped or "interrupted"
            if self.dry_run and st.status != "SKIPPED":
                st.status = "DRY_RUN"
        total = MarketStats(M.BY_CODE["US"])
        for st in self.stats.values():
            for f in ("days_planned", "days_loaded", "days_no_data", "days_failed",
                      "reports_requested", "records_fetched", "records_inserted",
                      "records_updated", "records_unchanged", "records_skipped",
                      "schema_changes", "api_retries", "api_failures", "db_failures"):
                setattr(total, f, getattr(total, f) + getattr(st, f))
            total.new_columns += [c for c in st.new_columns if c not in total.new_columns]
        statuses = {st.final_status() for st in self.stats.values()}
        overall = ("INTERRUPTED" if interrupted else "DRY_RUN" if self.dry_run else
                   "SUCCESS" if statuses <= {"SUCCESS", "SKIPPED"} else
                   "INCOMPLETE" if statuses <= {"SUCCESS", "SKIPPED", "INCOMPLETE"} else
                   "FAILED" if statuses <= {"FAILED", "SKIPPED"} else "PARTIAL")
        self.console.stop()
        quiet = {"extra": {"file_only": True}}      # the terminal gets the summary table
        log.info("─── summary · execution %s ───", self.execution_id, **quiet)
        for code, st in self.stats.items():
            log.info("  %-3s %-11s days %d/%d loaded%s%s · rows %d new, %d updated, %d unchanged"
                     "%s", code, st.final_status(), st.days_loaded + st.days_no_data,
                     st.days_planned,
                     f", {st.days_failed} failed" if st.days_failed else "",
                     f", {st.days_skipped} already loaded" if st.days_skipped else "",
                     st.records_inserted, st.records_updated, st.records_unchanged,
                     f" · {st.detail}" if st.status == "SKIPPED" else "", **quiet)
        if total.new_columns:
            log.info("  new columns this run: %s", "; ".join(total.new_columns), **quiet)
        for code, st in self.stats.items():
            if st.errors:
                log.info("  %s errors: %s", code, " | ".join(st.errors)[:4000], **quiet)
        log.info("  finished %s · %s · %d reports, %d rows fetched, %d API retries, execution %s",
                 overall, _duration(finished - self.started), total.reports_requested,
                 total.records_fetched, total.api_retries, self.execution_id, **quiet)

        self._summary_table(overall, finished)
        if interrupted:
            return EXIT_INTERRUPTED
        if any(st.auth_failed for st in self.stats.values()):
            return EXIT_AUTH
        if any(st.final_status() in ("FAILED", "PARTIAL") for st in self.stats.values()):
            return EXIT_FAILED
        return EXIT_OK

    # ── terminal presentation (interactive runs only) ────────────────────────
    def _header(self, runnable, plans) -> None:
        if not self.console.enabled:
            return
        s = ui.Style(self.console.style.on)
        froms = [st.date_from for st in self.stats.values() if st.date_from]
        tos = [st.date_to for st in self.stats.values() if st.date_to]
        mode = {"sync": f"Incremental sync · last {self.s.lookback_days} days re-fetched",
                "historical": "Historical backfill · loaded days skipped",
                "range": "Date range"}[self.mode]
        flags = [f for f, on in (("dry run", self.dry_run), ("force", self.force),
                                 ("resume", self.resume)) if on]
        days = sum(len(v) for v in plans.values())
        skipped = [f"{c}" for c, st in self.stats.items() if st.status == "SKIPPED"]
        rows = [
            ("Mode", mode + (s(f"  [{', '.join(flags)}]", ui.WARN) if flags else "")),
            ("Report days", f"{min(froms)} → {max(tos)}" if froms else "-"),
            ("Marketplaces", "  ".join(s(t.market.code, ui.BOLD, ui.OK) for t in runnable)
             + (s(f"   skipped: {' '.join(skipped)}", ui.MUTED) if skipped else "")),
            ("Reports to fetch", f"{days}  " + s(f"({', '.join(f'{r.upper()} {len(v)}' for r, v in plans.items())})", ui.MUTED)),
            ("Destination", f"{self.s.db_name} · {self.s.table}"
             + (s("  (nothing is written)", ui.WARN) if self.dry_run else "")),
            ("Execution", s(self.execution_id, ui.MUTED)),
        ]
        from .. import __version__
        self.console.block(ui.card("Amazon Sales & Traffic", rows, s, right=f"v{__version__}"))

    def _summary_table(self, overall: str, finished) -> None:
        if not self.console.enabled:
            return
        s = ui.Style(self.console.style.on)
        rows = []
        for code, st in self.stats.items():
            status = st.final_status()
            note = st.detail if status == "SKIPPED" else (
                "; ".join(e.split(": ", 1)[-1] for e in st.errors[:1]) if st.errors else "")
            rows.append([s(code, ui.BOLD), s.badge(status),
                         "-" if status == "SKIPPED" else
                         f"{st.days_loaded + st.days_no_data}/{st.days_planned}"
                         + (f" +{st.days_skipped}" if st.days_skipped else ""),
                         f"{st.records_inserted:,}", f"{st.records_updated:,}",
                         f"{st.records_unchanged:,}",
                         s(str(st.days_failed), ui.BAD) if st.days_failed else "0",
                         str(len(st.new_columns)) if st.new_columns else "-",
                         s(note[:60], ui.MUTED)])
        headers = ["Market", "Status", "Days", "New rows", "Updated", "Unchanged", "Failed",
                   "New fields", "Note"]
        table = ui.table(headers, rows, s, align="<<>>>>>><")
        took = _duration(finished - self.started)
        footer = (f"  {s.badge(overall)}   {s(took, ui.MUTED)}   "
                  f"{s('log: logs/amazon_sales_traffic_' + dt.date.today().strftime('%Y%m%d') + '.log', ui.MUTED)}")
        print("\n" + table + "\n" + footer + "\n", file=self.console.stream, flush=True)


def _clean(value: object, limit: int = 20) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text[:limit] or None


def _duration(delta: dt.timedelta) -> str:
    seconds = int(delta.total_seconds())
    return f"{seconds // 60}m {seconds % 60:02d}s"
