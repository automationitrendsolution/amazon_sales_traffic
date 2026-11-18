"""Apply field-detection results to `amazon_sales_traffic` - no other table is used.

The mapping is the table itself: each metric column's COMMENT names the Amazon field it holds
(`trafficByAsin.sessionsB2B`). On every run the mapping is rebuilt from information_schema, so
a column added for a new Amazon metric is permanent the moment it exists. Every change is
written to the run log (WARNING), which is the audit trail.

Serialised twice over: a threading lock for the region workers of this process, and a MySQL
GET_LOCK for any other process (a manual run overlapping cron). MySQL commits implicitly around
ALTER TABLE, so every step is idempotent: a re-run finds the column and carries on.
"""

from __future__ import annotations

import re
import threading

from ..config.settings import Settings
from ..database import migrations, models
from ..database import repository as repo
from ..database.connection import named_lock, run_in_transaction
from ..database.models import Mapping
from ..parsers.report_parser import ParsedReport
from ..utils.logger import get_logger
from . import field_detection_service as detection

log = get_logger("schema")
_PROCESS_LOCK = threading.Lock()
_FIELD_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$")


class SchemaEvolution:
    def __init__(self, settings: Settings, execution_id: str | None = None,
                 dry_run: bool = False) -> None:
        self.s = settings
        self.execution_id = execution_id
        self.dry_run = dry_run
        self.table = settings.tables["facts"]
        self.mappings: dict[tuple[str, str], Mapping] = {
            m.key: m for m in models.builtin_mappings()}

    @property
    def lock_name(self) -> str:
        return f"{self.s.table}:schema"[:64]

    # ── mapping from the table's own columns ────────────────────────────────
    def _read_mappings(self, cur) -> dict[tuple[str, str], Mapping]:
        out = {m.key: m for m in models.builtin_mappings()}
        builtin_cols = {m.normalized_column for m in out.values()}
        for column, (col_type, comment) in migrations.column_comments(cur, self.table).items():
            if column in models.FACT_FIXED or not _FIELD_RE.fullmatch(comment):
                continue
            data_type = migrations.column_type_name(col_type)
            if not data_type:
                continue
            existing = out.get((models.SECTION, comment))
            if existing:
                existing.normalized_column, existing.data_type = column, data_type
                continue
            source = "auto" if column not in builtin_cols else "builtin"
            out[(models.SECTION, comment)] = models.mapping_for(comment, data_type, "active",
                                                                source, column)
        return out

    def prepare(self, conn) -> list[str]:
        """Create the table / missing structural columns; load the mapping. Returns changes."""
        changes: list[str] = []
        with _PROCESS_LOCK, named_lock(conn, self.lock_name):
            def work(cur):
                for table in migrations.ensure_tables(cur, self.s):
                    changes.append(f"created table {table}")
                for table, column, definition in migrations.missing_fixed_columns(cur, self.s):
                    migrations.add_fixed_column(cur, self.s, table, column, definition)
                    changes.append(f"added column {table}.{column}")
                self.mappings = self._read_mappings(cur)
                changes.extend(self._ensure_active_columns(cur))
                if migrations.reorder_columns(cur, self.s, self.table):
                    changes.append(f"reordered {self.table} columns like business_reports")
            run_in_transaction(conn, work)
        for change in changes:
            log.info("schema: %s", change)
        return changes

    def load(self, conn) -> None:
        """Read-only (dry runs): the mapping as the table defines it, if the table exists."""
        with conn.cursor() as cur:
            if migrations.table_exists(cur, self.table):
                self.mappings = self._read_mappings(cur)
        conn.commit()

    def _ensure_active_columns(self, cur) -> list[str]:
        """Every builtin field must have its column (e.g. a table made by an older version)."""
        changes = []
        have = migrations.columns(cur, self.table)
        for m in self.mappings.values():
            if m.status == "active" and m.data_type and m.normalized_column not in have:
                if migrations.add_metric_column(cur, self.s, self.table, m.normalized_column,
                                                m.data_type, m.source_field):
                    have[m.normalized_column] = m.data_type
                    changes.append(f"added column {self.table}.{m.normalized_column}")
        return changes

    # ── per report ───────────────────────────────────────────────────────────
    def active(self, section: str = models.SECTION) -> dict[str, Mapping]:
        return {m.source_field: m for m in self.mappings.values()
                if m.section == section and m.status == "active" and m.normalized_column
                and m.data_type}

    def apply(self, conn, report: ParsedReport, marketplace: str) -> dict:
        """Detect and apply field changes for one report. Returns a summary for the run log."""
        summary = {"new_columns": [], "review": [], "missing": [], "widened": [],
                   "conflicts": [], "schema_changes": 0}
        if self.dry_run or conn is None:
            d = detection.detect(report, models.SECTION, self.mappings, marketplace,
                                 self.s.auto_approve_fields)
            self._summarise(d, summary)
            summary["schema_changes"] = len(d.approved) + len(d.widen)
            return summary

        with _PROCESS_LOCK, named_lock(conn, self.lock_name):
            def work(cur):
                self.mappings = self._read_mappings(cur)
                d = detection.detect(report, models.SECTION, self.mappings, marketplace,
                                     self.s.auto_approve_fields)
                for m in d.approved:
                    sql = migrations.add_metric_column(cur, self.s, self.table,
                                                       m.normalized_column, m.data_type,
                                                       m.source_field)
                    if sql:
                        summary["schema_changes"] += 1
                        log.warning("schema change: %s", sql)
                    self.mappings[m.key] = m
                for w in d.widen:
                    sql = migrations.widen_metric_column(cur, self.s, self.table,
                                                         w.mapping.normalized_column,
                                                         w.old_type, w.new_type)
                    w.mapping.data_type = w.new_type
                    if sql:
                        summary["schema_changes"] += 1
                        log.warning("schema change: %s", sql)
                self._summarise(d, summary)
            run_in_transaction(conn, work)
        return summary

    @staticmethod
    def _summarise(d: detection.Detection, summary: dict) -> None:
        summary["new_columns"] += [f"{m.normalized_column} ({m.source_field}, {m.category})"
                                   for m in d.approved]
        summary["review"] += [f"{m.source_field}: {m.notes}" for m in d.review]
        summary["missing"] += [m.source_field for m in d.missing]
        summary["widened"] += [f"{w.mapping.normalized_column} {w.old_type}->{w.new_type}"
                               for w in d.widen]
        summary["conflicts"] += [f"{m.source_field}: {why}" for m, why in d.type_conflicts]

    # ── manual decisions (CLI) ───────────────────────────────────────────────
    def decide(self, conn, source_field: str, action: str, column: str | None = None) -> str:
        """approve a held field (derived column name), or map it onto a chosen column.

        Values earlier runs kept in extra_json are moved into the column."""
        if not _FIELD_RE.fullmatch(source_field):
            raise ValueError(f"{source_field!r} is not an Amazon field path "
                             f"(e.g. salesByAsin.unitsShipped)")
        with _PROCESS_LOCK, named_lock(conn, self.lock_name):
            def work(cur):
                mappings = self._read_mappings(cur)
                if (models.SECTION, source_field) in mappings:
                    current = mappings[(models.SECTION, source_field)]
                    raise ValueError(f"{source_field} is already stored in "
                                     f"{current.normalized_column}")
                cur.execute(f"SELECT JSON_EXTRACT(extra_json, %s) FROM `{self.table}` WHERE "
                            f"JSON_CONTAINS_PATH(extra_json, 'one', %s) LIMIT 200",
                            (f'$."{source_field}"', f'$."{source_field}"'))
                samples = [r[0] for r in cur.fetchall()]
                if not samples:
                    raise ValueError(f"{source_field} has not been seen in any stored row")
                data_type = _sample_type(samples)
                if not data_type:
                    raise ValueError(f"{source_field} holds non-numeric values - it cannot "
                                     f"become a column")
                target = column if action == "map" else None
                m = models.mapping_for(source_field, data_type, "active",
                                       "manual" if action == "map" else "auto", target)
                if action == "map":
                    if not column or not migrations.safe_column(column) or \
                            column in models.FACT_FIXED:
                        raise ValueError(f"--map-field needs a valid, non-structural column "
                                         f"name, got {column!r}")
                    owner = next((x for x in mappings.values()
                                  if x.normalized_column == column), None)
                    if owner:
                        raise ValueError(f"column {column} already holds {owner.source_field}")
                sql = migrations.add_metric_column(cur, self.s, self.table, m.normalized_column,
                                                   data_type, source_field)
                if sql is None:
                    raise ValueError(f"column {m.normalized_column} already exists for another "
                                     f"field - use --map-field {source_field}=<NewColumn>")
                moved = repo.backfill_column_from_extra(cur, self.table, m.normalized_column,
                                                        source_field, data_type)
                log.warning("schema change (%s by operator): %s; %d stored rows moved from "
                            "extra_json", action, sql, moved)
                return (f"{source_field} -> {self.table}.{m.normalized_column} ({data_type}); "
                        f"{moved} stored rows filled from extra_json")
            return run_in_transaction(conn, work)


def _sample_type(samples: list) -> str | None:
    import json

    from ..parsers import normalizer as N
    kinds = set()
    for raw in samples:
        try:
            value = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
        except ValueError:
            return None
        kind = N.value_kind(value)
        if kind:
            kinds.add(kind)
    return N.infer_type(kinds)
