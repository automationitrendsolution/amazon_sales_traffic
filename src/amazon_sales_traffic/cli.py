"""Command line for the Amazon Sales & Traffic synchronisation.

    uv run python -m amazon_sales_traffic.cli --check
    uv run python -m amazon_sales_traffic.cli --list-marketplaces
    uv run python -m amazon_sales_traffic.cli --sync [--marketplace US,UK,DE]
    uv run python -m amazon_sales_traffic.cli --sync --days 7          (weekly cron)
    uv run python -m amazon_sales_traffic.cli --year 2025 [--resume]
    uv run python -m amazon_sales_traffic.cli --historical --year 2024-2026
    uv run python -m amazon_sales_traffic.cli --historical [--resume]
    uv run python -m amazon_sales_traffic.cli --start-date 2026-01-01 --end-date 2026-11-17
    uv run python -m amazon_sales_traffic.cli --inspect-fields [--marketplace UK]
    uv run python -m amazon_sales_traffic.cli --check-schema

Exit status: 0 ok · 1 a marketplace/day failed · 2 configuration error ·
             3 authorisation refused (a person must re-authorise) · 130 interrupted
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import signal
import sys
from pathlib import Path

from . import __version__
from .api import sellers
from .api.reports import ReportsApi
from .api.sp_api_client import ApiError, AuthError
from .config import marketplaces as M
from .config import settings as S
from .database import migrations, models
from .database import repository as repo
from .database.connection import DatabaseError, connect
from .parsers import report_parser
from .services import field_detection_service as detection
from .services import marketplace_service
from .services.sales_traffic_service import (EXIT_AUTH, EXIT_CONFIG, EXIT_FAILED,
                                             EXIT_INTERRUPTED, EXIT_OK, SyncRunner, WorkItem,
                                             local_yesterday)
from .utils import console_ui as ui
from .utils.logger import get_logger, setup_logging
from .utils.retry import STOP, Interrupted
from .utils.validators import ValidationError, parse_date, parse_years

log = get_logger("cli")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="amazon_sales_traffic", description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    cmd = ap.add_mutually_exclusive_group()
    cmd.add_argument("--check", action="store_true",
                     help="validate settings, Amazon login per region and the database")
    cmd.add_argument("--list-marketplaces", action="store_true",
                     help="every marketplace with its token / authorisation / last load")
    cmd.add_argument("--sync", action="store_true",
                     help="incremental: the last LOOKBACK_DAYS (or --days) days, re-fetched "
                          "and upserted (Sunday cron: --days 7)")
    cmd.add_argument("--historical", action="store_true",
                     help="backfill up to two years (Amazon's limit); loaded days are skipped")
    cmd.add_argument("--inspect-fields", action="store_true",
                     help="fetch one report per marketplace and show every field and its mapping")
    cmd.add_argument("--check-schema", action="store_true",
                     help="the table's columns, their Amazon fields, fields awaiting review")
    cmd.add_argument("--migrate", action="store_true",
                     help="create / upgrade the table (also done by every sync)")
    cmd.add_argument("--health", action="store_true",
                     help="is every marketplace's data current? (for monitoring)")
    cmd.add_argument("--approve-field", metavar="FIELD",
                     help="approve a field held for review, e.g. salesByAsin.unitsShipped")
    cmd.add_argument("--map-field", metavar="FIELD=COLUMN",
                     help="store a field in an explicitly chosen column")
    cmd.add_argument("--file", type=Path, metavar="REPORT.json[.gz]",
                     help="load a report document saved to disk instead of calling Amazon")
    cmd.add_argument("--print-sql", action="store_true", help="print the table DDL and exit")
    cmd.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    ap.add_argument("--marketplace", metavar="CODES",
                    help="US or US,UK,DE or ALL (default: AMAZON_MARKETPLACES)")
    ap.add_argument("--start-date", metavar="YYYY-MM-DD", help="first report day")
    ap.add_argument("--end-date", metavar="YYYY-MM-DD",
                    help="last report day (default: yesterday in each marketplace)")
    ap.add_argument("--year", metavar="YYYY[-YYYY]",
                    help="whole calendar year(s): 2025, 2024-2026 or 2024,2025 (clamped to "
                         "Amazon's two years and to yesterday)")
    ap.add_argument("--days", type=int, metavar="N",
                    help="--sync: re-fetch the last N days instead of LOOKBACK_DAYS "
                         "(weekly cron uses 7)")
    ap.add_argument("--dry-run", action="store_true",
                    help="fetch and parse, write nothing to the database")
    ap.add_argument("--force", action="store_true",
                    help="request fresh reports even for days already loaded")
    ap.add_argument("--resume", action="store_true",
                    help="skip days already loaded and reuse reports already requested")
    ap.add_argument("--verbose", "-v", action="store_true", help="debug logging")
    ap.add_argument("--max-minutes", type=int, metavar="N",
                    help="stop requesting new reports after N minutes; the rest is fetched "
                         "next run (bounded nightly backfills)")
    ap.add_argument("--max-age-hours", type=int, default=36,
                    help="--health: newest load must be younger than this (default 36)")
    ap.add_argument("--env-file", type=Path, default=S.DEFAULT_ENV_FILE,
                    help=f"settings file (default {S.DEFAULT_ENV_FILE})")
    ap.add_argument("--no-animation", action="store_true",
                    help="plain log lines even on a terminal")
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)

    if args.print_sql:
        tables = S.Settings(client_id="", client_secret="").tables
        for ddl in models.all_ddl(tables).values():
            print(ddl + ";\n")
        return EXIT_OK

    try:
        start = parse_date(args.start_date, "--start-date") if args.start_date else None
        end = parse_date(args.end_date, "--end-date") if args.end_date else None
        if args.year:
            if start or end:
                ap.error("--year cannot be combined with --start-date / --end-date")
            start, end = parse_years(args.year)
    except ValidationError as exc:
        ap.error(str(exc))
    if args.days is not None:
        if not args.sync or start:
            ap.error("--days goes with --sync only (not with --start-date / --year)")
        if not 1 <= args.days <= 90:
            ap.error("--days must be between 1 and 90")
    if start and end and end < start:
        ap.error("--end-date is before --start-date")
    if end and not start and not (args.sync or args.historical):
        ap.error("--end-date needs --start-date (or --sync / --historical)")

    run_mode = ("sync" if args.sync else "historical" if args.historical else
                "range" if (start and not any((args.check, args.list_marketplaces,
                                               args.inspect_fields, args.check_schema,
                                               args.migrate, args.health, args.file,
                                               args.approve_field, args.map_field))) else None)
    if run_mode == "sync" and start:
        run_mode = "range"
    is_command = any((args.check, args.list_marketplaces, args.inspect_fields,
                      args.check_schema, args.migrate, args.health, args.file,
                      args.approve_field, args.map_field))
    if not run_mode and not is_command:
        ap.print_help()
        return EXIT_CONFIG

    if not S.load_env(args.env_file) and args.env_file != S.DEFAULT_ENV_FILE:
        print(f"CONFIG ERROR: {args.env_file} not found", file=sys.stderr)
        return EXIT_CONFIG
    needs_api = not (args.check_schema or args.migrate or args.health or args.approve_field
                     or args.map_field or args.file)
    needs_db = not (args.dry_run or args.inspect_fields or args.list_marketplaces)
    try:
        s = S.from_env(need_api=needs_api, need_db=needs_db)
        markets = S.parse_marketplaces(args.marketplace) if args.marketplace else None
    except S.ConfigError as exc:
        print(f"CONFIG ERROR: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    if args.days is not None:
        s = dataclasses.replace(s, lookback_days=args.days)

    animate = not args.no_animation and bool(run_mode or args.inspect_fields)
    title = f"Amazon Sales & Traffic · {run_mode or 'inspect'}"
    console = setup_logging(s.log_level, s.log_dir, s.secrets, args.verbose, title=title,
                            animate=animate, retention_days=s.log_retention_days,
                            quiet_when_piped=bool(run_mode))
    _install_signal_handlers()
    log.info("Amazon Sales & Traffic %s - %s", __version__,
             dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z"))
    for label, value in s.describe():
        log.debug("  %-20s %s", label, value)

    try:
        if run_mode:
            runner = SyncRunner(s, run_mode, markets=markets, start=start, end=end,
                                dry_run=args.dry_run, force=args.force, resume=args.resume,
                                console=console, max_minutes=args.max_minutes)
            return runner.run()
        if args.check:
            return cmd_check(s)
        if args.list_marketplaces:
            return cmd_list_marketplaces(s, markets)
        if args.inspect_fields:
            return cmd_inspect_fields(s, markets, start, console)
        if args.check_schema:
            return cmd_check_schema(s)
        if args.migrate:
            return cmd_migrate(s)
        if args.health:
            return cmd_health(s, markets, args.max_age_hours)
        if args.file:
            return cmd_file(s, args.file, args.dry_run)
        if args.approve_field:
            return cmd_decide(s, args.approve_field, "approve")
        if args.map_field:
            field, sep, column = args.map_field.partition("=")
            if not sep:
                ap.error("--map-field expects FIELD=COLUMN")
            return cmd_decide(s, field, "map", column.strip())
    except (Interrupted, KeyboardInterrupt):
        log.warning("interrupted")
        return EXIT_INTERRUPTED
    except DatabaseError as exc:
        log.error("%s", exc)
        return EXIT_FAILED
    finally:
        console.stop()
    return EXIT_OK


def _install_signal_handlers() -> None:
    def handler(signum, _frame):
        if STOP.is_set():
            raise KeyboardInterrupt
        STOP.set()
        get_logger().warning("%s received - finishing the current step, progress is kept "
                             "(send again to abort)", signal.Signals(signum).name)
    signal.signal(signal.SIGTERM, handler)
    signal.signal(signal.SIGINT, handler)


_S = ui.Style(ui.colour_enabled(sys.stdout))
_MARKS = {"✓": ui.OK, "✗": ui.BAD, "•": ui.WARN}


def _out(line: str = "") -> None:
    """Command output on stdout; ticks and crosses coloured on a terminal."""
    if _S.on:
        for mark, colour in _MARKS.items():
            line = line.replace(mark, _S(mark, colour, ui.BOLD))
        if line and not line.startswith(" ") and not line.startswith(("Code", "All", "Some")):
            line = _S(line, ui.BOLD, ui.ACCENT)
    print(line, flush=True)


# ── --check ─────────────────────────────────────────────────────────────────
def cmd_check(s: S.Settings) -> int:
    ok, auth_bad = True, False
    _out("Settings")
    for label, value in s.describe():
        _out(f"  {label:<20} {value}")
    _out("\nAmazon SP-API (Login with Amazon + Sellers API, per token)")
    done = set()
    for market in M.all_marketplaces():
        key = s.token_key_for(market)
        if not s.token_for(market) or key in done:
            continue
        done.add(key)
        client = marketplace_service.make_client(s, market)
        try:
            client.access_token()
            parts = sellers.participations(client)
            live = sorted(c for c, p in parts.items() if p["participating"])
            _out(f"  ✓ {key:<26} {market.region.upper()} login ok · authorised: {', '.join(live)}")
        except AuthError as exc:
            ok, auth_bad = False, True
            _out(f"  ✗ {key:<26} {exc}")
        except ApiError as exc:
            ok = False
            _out(f"  ✗ {key:<26} {exc}")
    if not done:
        ok = False
        _out("  ✗ no refresh token configured")

    _out("\nDatabase")
    try:
        conn = connect(s)
        with conn.cursor() as cur:
            cur.execute("SELECT VERSION()")
            version = cur.fetchone()[0]
            missing = [t for t in s.tables.values() if not migrations.table_exists(cur, t)]
        conn.close()
        _out(f"  ✓ {s.db_user}@{s.db_host}:{s.db_port}/{s.db_name} (MySQL {version})")
        if missing:
            _out(f"  • table {s.table} not created yet (the first sync or --migrate creates it)")
        else:
            _out(f"  ✓ table {s.table} present")
    except DatabaseError as exc:
        ok = False
        _out(f"  ✗ {exc}")
    _out("\n" + ("All checks passed." if ok else "Some checks FAILED."))
    return EXIT_OK if ok else (EXIT_AUTH if auth_bad else EXIT_CONFIG)


# ── --list-marketplaces ─────────────────────────────────────────────────────
def cmd_list_marketplaces(s: S.Settings, markets) -> int:
    targets = {t.market.code: t for t in marketplace_service.resolve(s, markets or ())}
    loaded = {}
    if s.db_host:
        try:
            conn = connect(s)
            with conn.cursor() as cur:
                if migrations.table_exists(cur, s.tables["facts"]):
                    loaded = repo.last_loaded(cur, s.tables["facts"], s.asin_granularity)
            conn.close()
        except DatabaseError:
            pass
    requested = set(markets or s.requested_markets)
    _out(_S(f"{'Code':<5}{'Country':<22}{'Region':<7}{'Configured':<11}{'Status':<18}"
            f"{'Last day loaded':<16}Detail", ui.BOLD))
    for m in M.all_marketplaces():
        t = targets.get(m.code)
        status = t.status if t else ("no_token" if not s.token_for(m) else "not_authorized")
        detail = t.detail if t else (f"{s.token_key_for(m)} is not authorised for {m.domain}"
                                     if s.token_for(m) else f"set {s.token_key_for(m)}")
        configured = "yes" if (not requested or m.code in requested) else "-"
        last = loaded.get(m.code, (None, None))[0]
        _out(f"{m.code:<5}{m.country:<22}{m.region.upper():<7}{configured:<11}"
             f"{ui.pad(_S.badge(status), 18)}{str(last or '-'):<16}{_S(detail, ui.MUTED)}")
    return EXIT_OK


# ── --inspect-fields ────────────────────────────────────────────────────────
def cmd_inspect_fields(s: S.Settings, markets, day: dt.date | None, console) -> int:
    targets = [t for t in marketplace_service.resolve(s, markets) if t.runnable]
    if not markets:
        targets = targets[:1]
    if not targets:
        log.error("no accessible marketplace")
        return EXIT_FAILED
    runner = SyncRunner(s, "range", dry_run=True, console=console)
    try:
        conn = connect(s)
        runner.evolution.load(conn)
        conn.close()
    except DatabaseError as exc:
        log.warning("database not reachable (%s) - comparing with the builtin mapping", exc)
    status = EXIT_OK
    reports = []
    for t in targets:
        report_day = day or local_yesterday(t.market)
        lane = console.lane(t.market.code, total=1)
        client = marketplace_service.make_client(s, t.market)
        api = ReportsApi(client)
        try:
            lane.update("requesting report", f"{t.market.code} {report_day}")
            rid = api.create_report(t.market.marketplace_id, report_day, s.asin_granularity)
            rep = api.wait(rid, s.poll_seconds, s.report_timeout_minutes,
                           on_status=lambda x: lane.update(f"Amazon: {x.lower()}"))
            if rep.get("processingStatus") != "DONE":
                lane.finish("failed", f"report {rep.get('processingStatus')}")
                log.warning("%s %s: report %s - nothing to inspect", t.market.code, report_day,
                            rep.get("processingStatus"))
                continue
            lane.update("downloading")
            parsed = api.download(rep["reportDocumentId"])
            lane.advance(len(parsed.sections["asin"]))
            lane.finish("ok", f"{len(parsed.sections['asin'])} ASIN rows")
            reports.append((t.market.code, report_day, parsed))
        except (ApiError, report_parser.ReportFormatError) as exc:
            lane.finish("failed", "error")
            log.error("%s: %s", t.market.code, exc)
            status = EXIT_FAILED
    console.stop()
    for code, report_day, parsed in reports:
        _print_fields(runner, code, report_day, parsed)
    return status


def _print_fields(runner: SyncRunner, code: str, day, parsed) -> None:
    mappings = runner.evolution.mappings
    _out(f"\n{code} {day} - {len(parsed.sections['asin'])} ASIN rows, "
         f"{len(parsed.sections['date'])} account-total row(s)")
    for section in ("asin",):
        d = detection.detect(parsed, section, mappings, code, runner.s.auto_approve_fields)
        verdict = {m.source_field: "NEW → column" for m in d.approved}
        verdict.update({m.source_field: "NEW → review" for m in d.review})
        verdict.update({m.source_field: "NEW, null only" for m in d.observing})
        notes = {m.source_field: m.notes for m in d.review}
        kinds = parsed.field_kinds(section)
        table = runner.s.tables["facts"]
        _out(f"\n  salesAndTrafficByAsin → {table}  (account totals are not stored)")
        _out(f"  {'Amazon field':<46}{'Column':<40}{'Category':<26}{'Type':<9}Status")
        for path in sorted(kinds):
            m = mappings.get((section, path))
            state = verdict.get(path) or (m.status if m else "?")
            col = (m.normalized_column if m else None) or \
                next((x.normalized_column for x in d.approved + d.review
                      if x.source_field == path), "-")
            cat = (m.category if m else None) or \
                next((x.category for x in d.approved + d.review if x.source_field == path), "")
            typ = (m.data_type if m else None) or ",".join(sorted(kinds[path])) or "null"
            _out(f"  {path:<46}{col or '-':<40}{cat:<26}{typ:<9}{state}"
                 + (f"  ({notes[path]})" if path in notes else ""))
        for m in d.missing:
            _out(f"  {m.source_field:<46}{m.normalized_column:<40}{m.category:<26}"
                 f"{m.data_type:<9}MISSING from this report")


# ── --check-schema / --migrate ──────────────────────────────────────────────
def cmd_check_schema(s: S.Settings) -> int:
    from .services.schema_evolution_service import SchemaEvolution
    conn = connect(s)
    try:
        with conn.cursor() as cur:
            table = s.tables["facts"]
            _out(f"Database {s.db_name} on {s.db_host}")
            if not migrations.table_exists(cur, table):
                _out(f"  ✗ {table} missing - run --migrate (or any sync) to create it")
                return EXIT_CONFIG
            cols = migrations.column_comments(cur, table)
            cur.execute(f"SELECT COUNT(*), COUNT(DISTINCT marketplace), MIN(`Date`), MAX(`Date`) "
                        f"FROM `{table}`")
            rows, markets, first, last = cur.fetchone()
            held = repo.held_fields(cur, table, dt.date.today() - dt.timedelta(days=30))
        evolution = SchemaEvolution(s)
        evolution.load(conn)
        _out(f"  ✓ {table}: {len(cols)} columns · {rows:,} rows · {markets} marketplace(s) · "
             f"{first or '-'} → {last or '-'}")
        mappings = sorted(evolution.mappings.values(), key=lambda m: (m.category, m.source_field))
        missing = [m for m in mappings if m.normalized_column not in cols]
        added = [m for m in mappings if m.mapping_source != "builtin"]
        _out(f"\nAmazon fields stored in columns: {len(mappings) - len(missing)} "
             f"({len(added)} added automatically after Amazon introduced them)")
        for m in added:
            _out(f"  + {m.normalized_column:<38} ← {m.source_field:<40} {m.category} / {m.segment}")
        for m in missing:
            _out(f"  ✗ {m.normalized_column:<38} ← {m.source_field:<40} COLUMN MISSING - run --migrate")
        _out("\nFields held in extra_json (last 30 days):")
        if not held:
            _out("  ✓ none - every reported field has a column")
        for name, count in held:
            _out(f"  • {name:<56} {count:,} rows")
        if any(not name.startswith("invalid value") for name, _ in held):
            _out("\nStore a held field:  --approve-field <field>   or   --map-field <field>=<Column>")
        return EXIT_FAILED if missing else EXIT_OK
    finally:
        conn.close()


def cmd_migrate(s: S.Settings) -> int:
    from .services.schema_evolution_service import SchemaEvolution
    conn = connect(s)
    try:
        changes = SchemaEvolution(s).prepare(conn)
    finally:
        conn.close()
    log.info("schema up to date (%d change%s)", len(changes), "" if len(changes) == 1 else "s")
    return EXIT_OK


def cmd_decide(s: S.Settings, field: str, action: str, column: str | None = None) -> int:
    from .services.schema_evolution_service import SchemaEvolution
    field = field.strip().removeprefix("asin:")
    conn = connect(s)
    try:
        message = SchemaEvolution(s).decide(conn, field, action, column)
    except ValueError as exc:
        log.error("%s", exc)
        return EXIT_CONFIG
    finally:
        conn.close()
    log.info("%s", message)
    return EXIT_OK


def cmd_health(s: S.Settings, markets, max_age_hours: int) -> int:
    """Healthy = every configured marketplace with a token has rows written recently."""
    wanted = set(markets or s.requested_markets)
    conn = connect(s)
    try:
        with conn.cursor() as cur:
            if not migrations.table_exists(cur, s.tables["facts"]):
                _out("UNHEALTHY: no data loaded yet (table missing)")
                return EXIT_FAILED
            loaded = repo.last_loaded(cur, s.tables["facts"], s.asin_granularity)
            cur.execute("SELECT UTC_TIMESTAMP()")
            now = cur.fetchone()[0]
    finally:
        conn.close()
    from .services.sales_traffic_service import NoDataDays
    no_data = NoDataDays(s.state_file)
    healthy = True
    for m in M.all_marketplaces():
        if wanted and m.code not in wanted:
            continue
        if not s.token_for(m) and m.code not in loaded:
            continue
        day, at = loaded.get(m.code, (None, None))
        answered = max(no_data.get(m.code).values(), default=None)   # "no data" is an answer
        if answered and (at is None or answered > at):
            at = answered
        age = (now - at).total_seconds() / 3600 if at else None
        bad = age is None or age > max_age_hours
        healthy &= not bad
        _out(f"  {'✗' if bad else '✓'} {m.code:<3} newest day {day or '-'}  last written "
             f"{f'{age:.1f}h ago' if age is not None else 'never'}")
    _out("HEALTHY" if healthy else f"UNHEALTHY: data not refreshed within {max_age_hours}h")
    return EXIT_OK if healthy else EXIT_FAILED


def cmd_file(s: S.Settings, path: Path, dry_run: bool) -> int:
    parsed = report_parser.load_file(path)
    ids = parsed.marketplace_ids
    market = M.BY_ID.get(ids[0]) if ids else None
    day_text = str(parsed.specification.get("dataStartTime") or "")[:10]
    if market is None or not day_text:
        log.error("%s: report specification names no known marketplace/day", path)
        return EXIT_CONFIG
    day = dt.date.fromisoformat(day_text)
    end_text = str(parsed.specification.get("dataEndTime") or "")[:10]
    if end_text and end_text != day_text:
        log.error("%s covers %s..%s - per-ASIN figures of a multi-day report are totals, "
                  "not daily values; load one-day reports only", path, day_text, end_text)
        return EXIT_CONFIG
    runner = SyncRunner(s, "range", dry_run=dry_run)
    conn = None if dry_run else connect(s)
    try:
        if conn is not None:
            runner.evolution.prepare(conn)
        result = runner.load_report(conn, parsed, WorkItem(market, day, report_id=None), None)
    finally:
        if conn is not None:
            conn.close()
    log.info("%s %s from %s: %s", market.code, day, path.name, result)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
