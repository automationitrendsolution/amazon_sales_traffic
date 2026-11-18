"""Safe, idempotent schema changes - the only code that issues DDL.

Allowed operations, and nothing else:
* CREATE TABLE IF NOT EXISTS for the job's one table;
* ALTER TABLE ... ADD COLUMN <metric> NULL       (only if the column does not exist yet);
* ALTER TABLE ... MODIFY COLUMN <metric> to a strictly wider numeric type (INT -> DECIMAL);
* ALTER TABLE ... MODIFY COLUMN <col> <its exact current definition> FIRST/AFTER - column order
  only (business_reports-like), each definition copied verbatim from SHOW CREATE TABLE.

No DROP, no RENAME, no type narrowing, no change to a table outside `Settings.tables`.
Every identifier passes validators.identifier() before it is placed in a statement.
"""

from __future__ import annotations

import re

from ..config import field_mappings as F
from ..config.settings import Settings
from ..utils.validators import ValidationError, identifier
from . import models

# Expected column definition fragments for upgrades of tables made by an older version.
_SQL_SHAPE = {"int": "int", "decimal": "decimal(14,4)", "money": "decimal(18,2)"}


class MigrationError(Exception):
    pass


def table_exists(cur, table: str) -> bool:
    cur.execute("SELECT 1 FROM information_schema.tables WHERE table_schema = DATABASE() "
                "AND table_name = %s", (table,))
    return cur.fetchone() is not None


def column_comments(cur, table: str) -> dict[str, tuple[str, str]]:
    """column name -> (column type, comment). The comment of a metric column is the Amazon
    field it holds - the persisted field mapping."""
    cur.execute("SELECT column_name, column_type, column_comment FROM information_schema.columns "
                "WHERE table_schema = DATABASE() AND table_name = %s ORDER BY ordinal_position",
                (table,))
    return {r[0]: (r[1].lower(), r[2] or "") for r in cur.fetchall()}


def columns(cur, table: str) -> dict[str, str]:
    """column name -> column type (lower case), in table order."""
    cur.execute("SELECT column_name, column_type FROM information_schema.columns "
                "WHERE table_schema = DATABASE() AND table_name = %s ORDER BY ordinal_position",
                (table,))
    return {r[0]: r[1].lower() for r in cur.fetchall()}


def _own_table(s: Settings, table: str) -> str:
    if table not in s.tables.values():
        raise MigrationError(f"refusing to alter {table!r}: not one of this job's tables")
    return identifier(table)


def ensure_tables(cur, s: Settings) -> list[str]:
    """Create any missing table. Returns the names created."""
    created = []
    for logical, ddl in models.all_ddl(s.tables).items():
        name = s.tables[logical]
        if not table_exists(cur, name):
            cur.execute(ddl)
            created.append(name)
    return created


def missing_fixed_columns(cur, s: Settings) -> list[tuple[str, str, str]]:
    """(table, column, definition) for structural columns a newer version added.

    Parsed out of the CREATE statements so upgrades never need hand-written ALTERs."""
    out = []
    for logical in s.tables:
        table = s.tables[logical]
        have = columns(cur, table)
        if not have:
            continue
        ddl = models.all_ddl(s.tables)[logical]
        for line in ddl.splitlines():
            m = re.match(r"\s+`([A-Za-z0-9_]+)`\s+(.+?),?$", line)
            if not m or m.group(1) in have:
                continue
            definition = m.group(2).rstrip(",")
            if "AUTO_INCREMENT" in definition.upper():
                continue
            # A NOT NULL column without default cannot be added to a populated table.
            if "NOT NULL" in definition.upper() and "DEFAULT" not in definition.upper():
                definition = definition.replace("NOT NULL", "NULL")
            out.append((table, m.group(1), definition))
    return out


def add_fixed_column(cur, s: Settings, table: str, column: str, definition: str) -> str:
    sql = f"ALTER TABLE {_own_table(s, table)} ADD COLUMN {identifier(column)} {definition}"
    cur.execute(sql)
    return sql


def add_metric_column(cur, s: Settings, table: str, column: str, data_type: str,
                      source_field: str) -> str | None:
    """Add one metric column (NULL, so no existing row changes). None if it already exists."""
    if data_type not in F.SQL_TYPES:
        raise MigrationError(f"unknown data type {data_type!r} for {column}")
    if column in columns(cur, table):
        return None
    comment = re.sub(r"[^A-Za-z0-9_.]", "", source_field)[:200]
    # Keep metrics together: right after the last metric column, before the technical tail.
    current = list(columns(cur, table))
    metrics = [c for c in current if c not in F.TAIL_COLUMNS]
    position = f" AFTER {identifier(metrics[-1])}" if metrics else ""
    sql = (f"ALTER TABLE {_own_table(s, table)} ADD COLUMN {identifier(column)} "
           f"{F.SQL_TYPES[data_type]} NULL COMMENT '{comment}'{position}")
    cur.execute(sql)
    return sql


def widen_metric_column(cur, s: Settings, table: str, column: str, old_type: str,
                        new_type: str) -> str | None:
    """INT -> DECIMAL(14,4) only: every INT value fits, so no data can change."""
    if (old_type, new_type) != ("int", "decimal"):
        raise MigrationError(f"refusing to change {column} from {old_type} to {new_type}")
    current = columns(cur, table).get(column, "")
    if current.startswith("decimal"):
        return None
    comment = column_comments(cur, table).get(column, ("", ""))[1]
    comment = re.sub(r"[^A-Za-z0-9_.]", "", comment)[:200]
    sql = (f"ALTER TABLE {_own_table(s, table)} MODIFY COLUMN {identifier(column)} "
           f"{F.SQL_TYPES[new_type]} NULL COMMENT '{comment}'")
    cur.execute(sql)
    return sql


def column_definitions(cur, table: str) -> dict[str, str]:
    """column -> its exact definition as SHOW CREATE TABLE prints it, in table order."""
    cur.execute(f"SHOW CREATE TABLE {identifier(table)}")
    ddl = cur.fetchone()[1]
    out = {}
    for line in ddl.splitlines():
        m = re.match(r"\s+`([^`]+)` (.+?),?$", line)
        if m:
            out[m.group(1)] = m.group(2)
    return out


def reorder_columns(cur, s: Settings, table: str) -> str | None:
    """Put the columns in business_reports-like order (models.desired_order). Data, types,
    defaults and comments are untouched: each column is re-stated with its own definition.
    None when the order is already right."""
    from . import models
    definitions = column_definitions(cur, table)
    current = list(definitions)
    wanted = models.desired_order(current)
    if wanted == current:
        return None
    clauses = []
    for i, name in enumerate(wanted):
        position = "FIRST" if i == 0 else f"AFTER {identifier(wanted[i - 1])}"
        clauses.append(f"MODIFY COLUMN {identifier(name)} {definitions[name]} {position}")
    sql = f"ALTER TABLE {_own_table(s, table)} " + ", ".join(clauses)
    cur.execute(sql)
    return sql


def column_type_name(sql_type: str) -> str | None:
    """Map an information_schema column_type back to int / decimal / money."""
    for name, shape in _SQL_SHAPE.items():
        if sql_type.startswith(shape):
            return name
    return None


def safe_column(name: str) -> bool:
    try:
        identifier(name)
        return True
    except ValidationError:
        return False
