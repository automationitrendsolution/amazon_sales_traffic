"""All reads and writes of `amazon_sales_traffic` (DDL lives in migrations.py).

Every value travels as a query parameter; identifiers are validated by
validators.identifier(). Writes never DELETE or TRUNCATE.

Upsert rule: a metric that Amazon reports as null (or stops reporting) never overwrites a value
already stored - `COALESCE(new.col, old.col)` - so a partial re-fetch cannot erase history.
`extra_json` and `report_id` are replaced: they always describe the latest fetch of that row,
which also moves `updated_at` on every reload (used to tell when a day was last fetched).
"""

from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal

from ..utils.validators import identifier

UTC = dt.timezone.utc


def utcnow() -> dt.datetime:
    return dt.datetime.now(UTC).replace(tzinfo=None, microsecond=0)


def _json_default(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    raise TypeError(type(value).__name__)


def to_json(value) -> str | None:
    if value in (None, {}, []):
        return None
    return json.dumps(value, default=_json_default, ensure_ascii=False, sort_keys=True)


# ── writes ───────────────────────────────────────────────────────────────────
def upsert(cur, table: str, rows: list[dict], columns: list[str], key_columns: tuple[str, ...],
           replace_columns: tuple[str, ...], batch_size: int) -> int:
    """INSERT ... ON DUPLICATE KEY UPDATE in batches. Returns MySQL's affected-row count
    (1 per inserted row, 2 per changed row, 0 per unchanged row)."""
    if not rows:
        return 0
    t = identifier(table)
    names = ", ".join(identifier(c) for c in columns)
    updates = []
    for c in columns:
        if c in key_columns:
            continue
        q = identifier(c)
        if c in replace_columns:
            updates.append(f"{q} = new_row.{q}")
        else:
            updates.append(f"{q} = COALESCE(new_row.{q}, {t}.{q})")
    one = "(" + ", ".join(["%s"] * len(columns)) + ")"
    affected = 0
    for start in range(0, len(rows), batch_size):
        chunk = rows[start:start + batch_size]
        sql = (f"INSERT INTO {t} ({names}) VALUES {', '.join([one] * len(chunk))} AS new_row "
               f"ON DUPLICATE KEY UPDATE {', '.join(updates)}")
        affected += cur.execute(sql, [r.get(c) for r in chunk for c in columns])
    return affected


def count_rows(cur, table: str, where: dict) -> int:
    clause = " AND ".join(f"{identifier(k)} = %s" for k in where)
    cur.execute(f"SELECT COUNT(*) FROM {identifier(table)} WHERE {clause}", list(where.values()))
    return int(cur.fetchone()[0])


def backfill_column_from_extra(cur, table: str, column: str, source_field: str,
                               data_type: str) -> int:
    """Move values an older run parked in extra_json into a newly approved column."""
    t, c = identifier(table), identifier(column)
    key = source_field.replace('"', "")
    path = f'$."{key}".amount' if data_type == "money" else f'$."{key}"'
    remove = f'$."{key}"'
    cast = "SIGNED" if data_type == "int" else "DECIMAL(18,4)"
    return cur.execute(
        f"UPDATE {t} SET {c} = CAST(JSON_UNQUOTE(JSON_EXTRACT(extra_json, %s)) AS {cast}), "
        f"extra_json = NULLIF(JSON_REMOVE(extra_json, %s), JSON_OBJECT()) "
        f"WHERE {c} IS NULL AND JSON_CONTAINS_PATH(extra_json, 'one', %s) "
        f"AND JSON_TYPE(JSON_EXTRACT(extra_json, %s)) IN ('INTEGER', 'DOUBLE', 'DECIMAL', "
        f"'UNSIGNED INTEGER')",
        (path, remove, path, path))


def backfill_brands(cur, table: str, market: str) -> int:
    """Give rows without a brand the brand the same ASIN carries on any other day."""
    t = identifier(table)
    return cur.execute(
        f"UPDATE {t} JOIN (SELECT Child_ASIN AS asin, MAX(brandname) AS brand FROM {t} "
        f"WHERE marketplace = %s AND brandname IS NOT NULL GROUP BY Child_ASIN) known "
        f"ON known.asin = {t}.Child_ASIN SET {t}.brandname = known.brand "
        f"WHERE {t}.marketplace = %s AND {t}.brandname IS NULL", (market, market))


# ── reads ────────────────────────────────────────────────────────────────────
def loaded_days(cur, table: str, market: str, granularity: str, start: dt.date,
                end: dt.date) -> dict[dt.date, dt.datetime]:
    """report day -> when it was last (re)loaded, for days that have rows."""
    cur.execute(f"SELECT `Date`, MAX(updated_at) FROM {identifier(table)} WHERE marketplace = %s "
                f"AND asin_granularity = %s AND `Date` BETWEEN %s AND %s GROUP BY `Date`",
                (market, granularity, start, end))
    return {r[0]: r[1] for r in cur.fetchall()}


def last_loaded(cur, table: str, granularity: str) -> dict[str, tuple]:
    """marketplace -> (latest report day stored, last time anything was written)."""
    cur.execute(f"SELECT marketplace, MAX(`Date`), MAX(updated_at) FROM {identifier(table)} "
                f"WHERE asin_granularity = %s GROUP BY marketplace", (granularity,))
    return {r[0]: (r[1], r[2]) for r in cur.fetchall()}


def known_brands(cur, table: str, market: str, asins: list[str]) -> dict[str, str]:
    """child ASIN -> brand already stored for it in this marketplace (the brand cache)."""
    out: dict[str, str] = {}
    for start in range(0, len(asins), 1000):
        chunk = asins[start:start + 1000]
        if not chunk:
            continue
        cur.execute(f"SELECT Child_ASIN, MAX(brandname) FROM {identifier(table)} "
                    f"WHERE marketplace = %s AND brandname IS NOT NULL AND Child_ASIN IN "
                    f"({', '.join(['%s'] * len(chunk))}) GROUP BY Child_ASIN", [market, *chunk])
        out.update({r[0]: r[1] for r in cur.fetchall()})
    return out


def held_fields(cur, table: str, since: dt.date) -> list[tuple[str, int]]:
    """Amazon fields sitting in extra_json (no approved column), with how many rows hold them."""
    cur.execute(f"SELECT extra_json FROM {identifier(table)} WHERE extra_json IS NOT NULL "
                f"AND `Date` >= %s", (since,))
    counts: dict[str, int] = {}
    for (raw,) in cur.fetchall():
        try:
            data = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
        except ValueError:
            continue
        for key, value in (data or {}).items():
            names = [f"invalid value: {k}" for k in value] if key == "_invalid" and \
                isinstance(value, dict) else [key]
            for name in names:
                counts[name] = counts.get(name, 0) + 1
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
