"""Input validation: dates, ASINs and - above all - SQL identifiers.

Column names are generated from Amazon's field names, so they reach ALTER TABLE / INSERT
statements. Parameters cannot carry identifiers, so every identifier passes `identifier()`
first: a strict whitelist pattern, then backtick quoting.
"""

from __future__ import annotations

import datetime as dt
import re

_IDENT_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
_ASIN_RE = re.compile(r"^[A-Z0-9]{10}$")
# MySQL reserved words that a generated name could plausibly collide with.
_RESERVED = {"date", "key", "order", "group", "index", "table", "column", "select", "from",
             "where", "range", "rank", "rows", "row", "status", "value", "values", "interval"}


class ValidationError(ValueError):
    pass


def identifier(name: str) -> str:
    """Return `name` backtick-quoted if it is a safe identifier, else raise."""
    if not isinstance(name, str) or not _IDENT_RE.fullmatch(name):
        raise ValidationError(f"unsafe SQL identifier {name!r}")
    return f"`{name}`"


def is_safe_identifier(name: str) -> bool:
    return isinstance(name, str) and bool(_IDENT_RE.fullmatch(name)) and \
        name.lower() not in _RESERVED


def parse_date(value: str, label: str = "date") -> dt.date:
    try:
        return dt.date.fromisoformat(value.strip())
    except (ValueError, AttributeError):
        raise ValidationError(f"{label} {value!r} is not a YYYY-MM-DD date") from None


def is_asin(value: object) -> bool:
    return isinstance(value, str) and bool(_ASIN_RE.fullmatch(value))
