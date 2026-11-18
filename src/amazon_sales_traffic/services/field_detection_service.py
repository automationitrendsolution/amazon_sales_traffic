"""Compare the fields a report actually contains with the stored mapping.

For every field path in a report section the outcome is one of:

  known & active        values are stored in the mapped column
  new, auto-approved    a numeric field with a clean, unused column name, no sign of being a
                        renamed existing field -> a column is created and the values stored
  new, pending_review   anything uncertain: not a plain number, a column name already used by
                        another field (ambiguous), looks like a rename of a field that went
                        missing in the same report, or auto-approval is switched off.
                        Values go to extra_json; `--approve-field` / `--map-field` decide later
                        (re-evaluated, and logged, on every report until then)
  new, observing        seen only as null so far: type unknown, re-evaluated on the next report

Known active fields absent from a report are reported as missing (Amazon can omit B2B fields
where Amazon Business is not offered); they are never dropped.

The rules never rename a column on name similarity: similarity only ever makes a field LESS
trusted (review), never maps it onto an existing column.
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass, field

from ..database.models import FACT_FIXED, Mapping
from ..parsers import normalizer as N
from ..parsers.report_parser import ParsedReport
from ..utils.validators import is_safe_identifier

RENAME_SIMILARITY = 0.8
RESERVED_COLUMNS = {c.lower() for c in FACT_FIXED}


@dataclass
class Widening:
    mapping: Mapping
    old_type: str
    new_type: str


@dataclass
class Detection:
    section: str
    approved: list[Mapping] = field(default_factory=list)      # new -> create column
    review: list[Mapping] = field(default_factory=list)        # new -> held for review
    observing: list[Mapping] = field(default_factory=list)     # only nulls so far
    missing: list[Mapping] = field(default_factory=list)       # active, absent this time
    widen: list[Widening] = field(default_factory=list)
    type_conflicts: list[tuple[Mapping, str]] = field(default_factory=list)
    seen: list[Mapping] = field(default_factory=list)          # existing mappings present

    @property
    def changed(self) -> bool:
        return bool(self.approved or self.review or self.observing or self.widen)


def _similar(a: str, b: str) -> float:
    a_base, a_b2b = N.split_b2b(N.leaf_of(a))
    b_base, b_b2b = N.split_b2b(N.leaf_of(b))
    if a_b2b != b_b2b:
        return 0.0
    return difflib.SequenceMatcher(None, a_base.lower(), b_base.lower()).ratio()


def _new_mapping(section: str, path: str, data_type: str | None, marketplace: str) -> Mapping:
    return Mapping(section=section, source_field=path, normalized_column=N.column_name(path),
                   display_name=N.display_name(path), category=N.category(path),
                   segment=N.segment(path), data_type=data_type, status="pending_review",
                   mapping_source="auto", marketplace=marketplace)


def detect(report: ParsedReport, section: str, mappings: dict[tuple[str, str], Mapping],
           marketplace: str, auto_approve: bool) -> Detection:
    out = Detection(section=section)
    if not report.sections.get(section):
        return out                      # no rows: nothing can be judged present or missing
    kinds = report.field_kinds(section)
    known = {m.source_field: m for m in mappings.values() if m.section == section}

    out.missing = [m for path, m in known.items() if path not in kinds and m.status == "active"]
    out.seen = [m for path, m in known.items() if path in kinds]

    # Columns already claimed, and by which field.
    claimed: dict[str, str] = {}
    for m in known.values():
        if m.normalized_column:
            claimed[m.normalized_column.lower()] = m.source_field

    # Fields to (re)evaluate: never-seen ones, plus 'observing' ones that may now have a type.
    candidates = [p for p in kinds if p not in known or known[p].status == "observing"]
    new_columns: dict[str, list[str]] = {}
    for path in candidates:
        new_columns.setdefault(N.column_name(path).lower(), []).append(path)

    for path in sorted(candidates):
        data_type = N.infer_type(kinds[path])
        m = known.get(path) or _new_mapping(section, path, data_type, marketplace)
        m.data_type = data_type
        col = m.normalized_column or ""
        reasons = []
        if not kinds[path]:
            m.status, m.notes = "observing", "only null values seen so far - type unknown"
            out.observing.append(m)
            continue
        if data_type is None:
            reasons.append(f"values are not plain numbers ({', '.join(sorted(kinds[path]))})")
        if not col or not is_safe_identifier(col):
            reasons.append(f"no safe column name can be derived ({col!r})")
        elif col.lower() in RESERVED_COLUMNS:
            reasons.append(f"column name {col} is reserved for a structural column")
        elif col.lower() in claimed and claimed[col.lower()] != path:
            reasons.append(f"ambiguous: column {col} already holds {claimed[col.lower()]}")
        elif len(new_columns.get(col.lower(), [])) > 1:
            others = [p for p in new_columns[col.lower()] if p != path]
            reasons.append(f"ambiguous: {', '.join(others)} would use the same column {col}")
        renamed = [old for old in out.missing if _similar(path, old.source_field)
                   >= RENAME_SIMILARITY]
        if renamed:
            reasons.append("possible rename of " + ", ".join(o.source_field for o in renamed)
                           + " (missing from this report) - not merged automatically")
        if not reasons and not auto_approve:
            reasons.append("AMAZON_SALES_TRAFFIC_AUTO_APPROVE_FIELDS is off")

        if reasons:
            m.status, m.notes = "pending_review", "; ".join(reasons)
            out.review.append(m)
        else:
            m.status, m.notes = "active", "auto-approved: new numeric field"
            out.approved.append(m)
            claimed[col.lower()] = path

    # Active fields whose values changed shape.
    for path, m in known.items():
        if m.status != "active" or path not in kinds or not kinds[path] or not m.data_type:
            continue
        observed = N.infer_type(kinds[path])
        if observed is None:
            out.type_conflicts.append((m, f"now reports {', '.join(sorted(kinds[path]))}"))
        elif observed != m.data_type:
            wider = N.widen(m.data_type, observed)
            if wider and wider != m.data_type:
                out.widen.append(Widening(m, m.data_type, wider))
            elif wider is None:
                out.type_conflicts.append((m, f"was {m.data_type}, now {observed}"))
    return out
