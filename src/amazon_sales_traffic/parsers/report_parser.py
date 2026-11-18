"""Parse a GET_SALES_AND_TRAFFIC_REPORT document (JSON) into flat rows.

Document shape (verified against live US and UK reports, 2026-11-18):

    {"reportSpecification": {..., "marketplaceIds": ["A1F83G8C2ARO7P"], "dataStartTime": ...},
     "salesAndTrafficByDate": [{"date": "2026-11-16", "salesByDate": {...}, "trafficByDate": {...}}],
     "salesAndTrafficByAsin": [{"parentAsin": ..., "childAsin": ..., ["sku": ...,]
                                "salesByAsin": {...}, "trafficByAsin": {...}}]}

Nothing is assumed about which metrics exist: every leaf under each row is collected under its
dotted path (``trafficByAsin.sessionsB2B``), money objects ({amount, currencyCode}) are kept
whole as one leaf, and the field-detection service decides what each path maps to.
"""

from __future__ import annotations

import gzip
import json
from dataclasses import dataclass, field
from pathlib import Path

from ..config.field_mappings import IDENTITY_FIELDS
from .normalizer import value_kind

SECTION_KEYS = {"asin": "salesAndTrafficByAsin", "date": "salesAndTrafficByDate"}


class ReportFormatError(ValueError):
    pass


@dataclass
class Row:
    identity: dict[str, object]                     # parentAsin/childAsin/sku, or date
    fields: dict[str, object]                       # dotted path -> raw value


@dataclass
class ParsedReport:
    specification: dict
    sections: dict[str, list[Row]]
    unknown_sections: list[str] = field(default_factory=list)

    @property
    def marketplace_ids(self) -> list[str]:
        return list(self.specification.get("marketplaceIds") or [])

    def field_kinds(self, section: str) -> dict[str, set[str]]:
        """Every field path seen in a section, with the value kinds observed for it."""
        seen: dict[str, set[str]] = {}
        for row in self.sections.get(section, []):
            for path, value in row.fields.items():
                kinds = seen.setdefault(path, set())
                kind = value_kind(value)
                if kind:
                    kinds.add(kind)
        return seen


def _flatten(obj: dict, prefix: str, out: dict) -> None:
    for key, value in obj.items():
        path = f"{prefix}{key}"
        if isinstance(value, dict) and value_kind(value) != "money":
            _flatten(value, path + ".", out)
        else:
            out[path] = value


def parse_rows(items: list, section: str) -> list[Row]:
    if not isinstance(items, list):
        raise ReportFormatError(f"{SECTION_KEYS[section]} is not a list")
    identity_keys = IDENTITY_FIELDS[section]
    rows = []
    for item in items:
        if not isinstance(item, dict):
            raise ReportFormatError(f"{SECTION_KEYS[section]} contains a non-object row")
        identity = {k: item.get(k) for k in identity_keys if k in item}
        fields: dict[str, object] = {}
        _flatten({k: v for k, v in item.items() if k not in identity_keys}, "", fields)
        rows.append(Row(identity=identity, fields=fields))
    return rows


def parse(document: dict) -> ParsedReport:
    if not isinstance(document, dict):
        raise ReportFormatError("report document is not a JSON object")
    spec = document.get("reportSpecification") or {}
    if spec.get("reportType") not in (None, "GET_SALES_AND_TRAFFIC_REPORT"):
        raise ReportFormatError(f"unexpected report type {spec.get('reportType')!r}")
    sections = {name: parse_rows(document.get(key) or [], name)
                for name, key in SECTION_KEYS.items()}
    known = set(SECTION_KEYS.values()) | {"reportSpecification"}
    unknown = sorted(k for k in document if k not in known)
    return ParsedReport(specification=spec, sections=sections, unknown_sections=unknown)


def load_bytes(data: bytes) -> ParsedReport:
    if data[:2] == b"\x1f\x8b":
        data = gzip.decompress(data)
    try:
        document = json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReportFormatError(f"report document is not valid JSON: {exc}") from None
    return parse(document)


def load_file(path: str | Path) -> ParsedReport:
    """Stream a (possibly gzipped) report file from disk."""
    path = Path(path)
    with path.open("rb") as fh:
        magic = fh.read(2)
    opener = gzip.open if magic == b"\x1f\x8b" else open
    try:
        with opener(path, "rt", encoding="utf-8-sig") as fh:
            document = json.load(fh)
    except (UnicodeDecodeError, json.JSONDecodeError, OSError) as exc:
        raise ReportFormatError(f"{path.name}: not a valid report document ({exc})") from None
    return parse(document)
