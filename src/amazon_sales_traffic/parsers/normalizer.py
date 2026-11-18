"""Turn Amazon field names into column names, categories and typed values.

Naming follows the existing business_reports convention so old and new columns read alike:

    sessions                 -> Sessions__Total            (verified legacy alias)
    unitsOrderedB2B          -> Units_Ordered__B2B         (legacy alias + B2B rule)
    browserSessionsB2B       -> Browser_Sessions__B2B      (mechanical: words, Title_Case)
    shippedProductSales      -> Shipped_Product_Sales

The result only ever contains [A-Za-z0-9_] and is checked again by validators.identifier()
before it reaches SQL.
"""

from __future__ import annotations

import math
import re
from decimal import Decimal, InvalidOperation

from ..config import field_mappings as F

_WORD_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\d|\b)|[A-Z]?[a-z]+|[A-Z]+|\d+")
MAX_COLUMN_LEN = 64


def split_b2b(leaf: str) -> tuple[str, bool]:
    if leaf.endswith("B2B") and len(leaf) > 3:
        return leaf[:-3], True
    return leaf, False


def leaf_of(source_field: str) -> str:
    return source_field.rsplit(".", 1)[-1]


def words(name: str) -> list[str]:
    name = re.sub(r"[^A-Za-z0-9]+", " ", name)
    return [w for part in name.split() for w in _WORD_RE.findall(part)]


def column_name(source_field: str) -> str:
    """Database column for an Amazon field path ('trafficByAsin.sessionsB2B')."""
    base, b2b = split_b2b(leaf_of(source_field))
    if base in F.LEGACY_ALIASES:
        col = F.LEGACY_ALIASES[base]
    else:
        parts = words(base)
        col = "_".join(p[:1].upper() + p[1:] for p in parts) if parts else ""
        if col and not col[0].isalpha():
            col = "M_" + col
    if b2b and col:
        col += "__B2B"
    return col[:MAX_COLUMN_LEN]


def display_name(source_field: str) -> str:
    base, b2b = split_b2b(leaf_of(source_field))
    label = " ".join(w[:1].upper() + w[1:] for w in words(base)) or leaf_of(source_field)
    return f"{label} – {'B2B' if b2b else 'Total'}"


def segment(source_field: str) -> str:
    return "B2B" if split_b2b(leaf_of(source_field))[1] else "Total"


def category(source_field: str) -> str:
    base = split_b2b(leaf_of(source_field))[0].lower()
    for needle, cat in F.CATEGORY_RULES:
        if needle in base:
            return cat
    return F.NEW_CATEGORY


def value_kind(value: object) -> str | None:
    """The data type a single reported value implies, or None for null."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "decimal"
    if isinstance(value, dict) and set(value) >= {"amount"} and set(value) <= {"amount",
                                                                                 "currencyCode"}:
        return "money"
    if isinstance(value, str):
        return "string"
    if isinstance(value, (list, dict)):
        return "complex"
    return "string"


def infer_type(kinds: set[str]) -> str | None:
    """Combine the kinds seen for one field across a report into a storable type.

    Returns int / decimal / money for numeric fields; None when the field is not a plain
    number (text, booleans, nested lists) - those are never auto-created as columns."""
    kinds = {k for k in kinds if k}
    if not kinds:
        return None
    if kinds == {"money"}:
        return "money"
    if kinds <= {"int"}:
        return "int"
    if kinds <= {"int", "decimal"}:
        return "decimal"
    return None


def widen(old: str, new: str) -> str | None:
    """A type that holds both, if a lossless widening exists (int -> decimal); else None."""
    if old == new:
        return old
    if {old, new} == {"int", "decimal"}:
        return "decimal"
    return None


def coerce(value: object, data_type: str) -> tuple[object, bool]:
    """Convert a reported value for a column of `data_type`.

    Returns (value, ok). NULL stays NULL (never 0). A value that is not a number of the right
    shape, or would overflow the column, returns (None, False) so the caller keeps the raw
    value in extra_json instead of losing it or failing the batch."""
    if value is None:
        return None, True
    if data_type == "money":
        if not isinstance(value, dict):
            return None, False
        value = value.get("amount")
        if value is None:
            return None, True
    if isinstance(value, bool):
        return None, False
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None, False
    if not number.is_finite() or (isinstance(value, float) and not math.isfinite(value)):
        return None, False
    if abs(number) > Decimal(str(F.TYPE_LIMITS[data_type])):
        return None, False
    if data_type == "int":
        if number != number.to_integral_value():
            return None, False
        return int(number), True
    places = Decimal("0.01") if data_type == "money" else Decimal("0.0001")
    return number.quantize(places), True


def currency_of(value: object) -> str | None:
    if isinstance(value, dict):
        code = value.get("currencyCode")
        if isinstance(code, str) and re.fullmatch(r"[A-Z]{3}", code):
            return code
    return None
