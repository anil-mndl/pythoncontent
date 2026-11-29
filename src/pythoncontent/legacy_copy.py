"""Opt-in, loss-averse MariaDB -> PostgreSQL relational snapshot copy.

No connections or environment loading occur on import. The default CLI operation
is read-only. ``--apply`` is restricted to an absent or empty target database.
The source is always read inside one read-only consistent snapshot; prepared
rows remain in memory, and diagnostics/reports never include their values.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
from typing import Any, Iterable

import psycopg
from psycopg import sql
from sqlalchemy.engine import make_url

from .config import load_environment


class CopyError(Exception):
    """A safe, value-free refusal or fidelity check failure."""


@dataclass(frozen=True)
class Column:
    name: str
    data_type: str
    column_type: str
    nullable: bool = False
    default: str | None = None
    extra: str = ""


@dataclass(frozen=True)
class Index:
    name: str
    columns: tuple[str, ...]
    unique: bool = False
    primary: bool = False
    prefix_lengths: tuple[int | None, ...] = ()
    index_type: str = "BTREE"


@dataclass(frozen=True)
class ForeignKey:
    name: str
    columns: tuple[str, ...]
    referenced_table: str
    referenced_columns: tuple[str, ...]
    on_update: str = "RESTRICT"
    on_delete: str = "RESTRICT"


@dataclass(frozen=True)
class Table:
    name: str
    columns: tuple[Column, ...]
    rows: tuple[tuple[Any, ...], ...]
    indexes: tuple[Index, ...] = ()
    foreign_keys: tuple[ForeignKey, ...] = ()
    auto_increment: int | None = None


@dataclass(frozen=True)
class Snapshot:
    tables: tuple[Table, ...]
    source_database: str = "biog"
    captured_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


@dataclass(frozen=True)
class PreparedColumn:
    source: Column
    target_type: str
    default: Any = None
    default_expression: bool = False


@dataclass(frozen=True)
class PreparedTable:
    source: Table
    columns: tuple[PreparedColumn, ...]
    rows: tuple[tuple[Any, ...], ...]
    conversions: tuple[dict[str, str], ...] = ()


def mysql_identifier(name: str) -> str:
    if "\0" in name:
        raise CopyError("NUL in SQL identifier")
    return "`" + name.replace("`", "``") + "`"


def _metadata_default(value: str | None) -> tuple[str | None, bool]:
    """MariaDB INFORMATION_SCHEMA quotes literals, but not SQL expressions."""
    if value is None or value.upper() == "NULL":
        return None, False
    if len(value) >= 2 and value[0] == value[-1] == "'":
        inner = value[1:-1].replace("''", "'")
        # MariaDB uses SQL backslash escapes in COLUMN_DEFAULT metadata.
        escapes = {"0": "\0", "n": "\n", "r": "\r", "t": "\t", "b": "\b", "Z": "\x1a"}
        inner = re.sub(r"\\(.)", lambda match: escapes.get(match[1], match[1]), inner)
        return inner, False
    if re.fullmatch(r"current_timestamp(?:\(\))?", value, re.IGNORECASE):
        return "CURRENT_TIMESTAMP", True
    return value, False


def _temporal(value: Any, kind: str) -> date | datetime:
    if kind == "date":
        if type(value) is date:
            return value
        if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            return date.fromisoformat(value)
    elif isinstance(value, datetime) and value.tzinfo is None:
        return value
    elif isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?", value):
        return datetime.fromisoformat(value)
    raise ValueError("invalid temporal value")


def _temporal_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if type(value) is date:
        return value.isoformat()
    if isinstance(value, str):
        return value
    raise CopyError("Unsupported temporal client value")


def _wire_bytes(value: Any) -> bytes:
    if isinstance(value, str):
        return value.encode("utf-8")
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value)
    raise CopyError("Unsupported text client value")


def _base_type(column: Column) -> str:
    kind = column.data_type.lower()
    declaration = column.column_type.lower()
    if kind == "int" and re.fullmatch(r"int(?:\(\d+\))?(?: unsigned)?", declaration):
        return "BIGINT" if "unsigned" in declaration else "INTEGER"
    if kind == "tinyint" and re.fullmatch(r"tinyint(?:\(\d+\))?(?: unsigned)?", declaration):
        return "SMALLINT"
    if kind == "float" and declaration == "float":
        return "DOUBLE PRECISION"
    if kind == "varchar" and (match := re.fullmatch(r"varchar\(([1-9]\d*)\)", declaration)):
        return f"VARCHAR({int(match[1])})"
    if kind == "text" and declaration == "text":
        return "TEXT"
    if kind == "date" and declaration == "date":
        return "DATE"
    if kind == "timestamp" and declaration == "timestamp":
        return "TIMESTAMP WITHOUT TIME ZONE"
    raise CopyError("Unsupported source column type")


def prepare_table(table: Table) -> PreparedTable:
    """Validate metadata and select any necessary whole-column TEXT fallback."""
    conversions: list[dict[str, str]] = []
    columns: list[PreparedColumn] = []
    for index in table.indexes:
        if any(length is not None for length in index.prefix_lengths):
            raise CopyError("Unsupported prefix index")
        if index.index_type.upper() != "BTREE":
            raise CopyError("Unsupported source index type")
        if not index.columns or not set(index.columns) <= {c.name for c in table.columns}:
            raise CopyError("Invalid source index metadata")
    for position, column in enumerate(table.columns):
        if column.extra.lower().strip() not in ("", "auto_increment"):
            raise CopyError("Unsupported source column extra clause")
        target_type = _base_type(column)
        default, expression = _metadata_default(column.default)
        if isinstance(default, str) and "\0" in default:
            raise CopyError("NUL in source default")
        values = [row[position] for row in table.rows]
        if column.data_type.lower() in ("text", "varchar"):
            invalid_utf8 = False
            for value in values:
                if value is not None:
                    raw = _wire_bytes(value)
                    if b"\0" in raw:
                        raise CopyError("NUL in source string")
                    try:
                        raw.decode("utf-8")
                    except UnicodeDecodeError:
                        invalid_utf8 = True
            if invalid_utf8:
                target_type = "BYTEA"
                default = _wire_bytes(default) if default is not None else None
                conversions.append({"table": table.name, "column": column.name, "target_type": "BYTEA", "reason": "invalid UTF-8 text"})
                if any(column.name in index.columns for index in table.indexes):
                    raise CopyError("Invalid UTF-8 in an indexed column requires manual collation review")
                if any(column.name in fk.columns for fk in table.foreign_keys):
                    raise CopyError("Invalid UTF-8 in a foreign key column is unsupported")
        elif column.data_type.lower() in ("date", "timestamp"):
            reason = None
            if default is not None and not expression:
                try:
                    _temporal(default, column.data_type.lower())
                except ValueError:
                    reason = "invalid temporal default"
            if reason is None:
                for value in values:
                    if value is not None:
                        try:
                            _temporal(value, column.data_type.lower())
                        except ValueError:
                            reason = "invalid temporal value"
                            break
            if reason:
                target_type = "TEXT"
                conversions.append({"table": table.name, "column": column.name, "target_type": "TEXT", "reason": reason})
            elif default is not None and not expression:
                default = _temporal(default, column.data_type.lower())
        elif default is not None and not expression:
            try:
                if target_type in ("SMALLINT", "INTEGER", "BIGINT"):
                    default = int(default)
                elif target_type == "DOUBLE PRECISION":
                    default = float(default)
            except (ValueError, TypeError):
                raise CopyError("Unsupported source default expression") from None
        if expression and column.data_type.lower() != "timestamp":
            raise CopyError("Unsupported source default expression")
        columns.append(PreparedColumn(column, target_type, default, expression))
    rows = []
    for row in table.rows:
        if len(row) != len(columns):
            raise CopyError("Source row width differs from column metadata")
        converted = []
        for value, column in zip(row, columns, strict=True):
            if value is None:
                if not column.source.nullable:
                    raise CopyError("NULL in non-nullable source column")
                converted.append(None)
                continue
            if column.source.data_type in ("timestamp", "date"):
                value = (_temporal_text(value) if column.target_type == "TEXT"
                         else _temporal(value, column.source.data_type))
            elif column.source.data_type in ("text", "varchar"):
                raw = _wire_bytes(value)
                value = raw if column.target_type == "BYTEA" else raw.decode("utf-8")
            if isinstance(value, str) and "\0" in value:
                raise CopyError("NUL in source string")
            if column.target_type in ("SMALLINT", "INTEGER", "BIGINT") and type(value) is not int:
                raise CopyError("Unsupported integer client value")
            if column.target_type == "DOUBLE PRECISION" and not isinstance(value, (float, int)):
                raise CopyError("Unsupported floating point client value")
            if (column.target_type == "TEXT" or column.target_type.startswith("VARCHAR")) and not isinstance(value, str):
                raise CopyError("Unsupported text client value")
            converted.append(value)
        rows.append(tuple(converted))
    return PreparedTable(table, tuple(columns), tuple(rows), tuple(conversions))


def prepare_snapshot(snapshot: Snapshot) -> tuple[PreparedTable, ...]:
    tables = tuple(prepare_table(table) for table in snapshot.tables)
    names = {table.source.name for table in tables}
    if len(names) != len(tables) or not tables:
        raise CopyError("Snapshot table names must be unique and nonempty")
    for table in tables:
        for fk in table.source.foreign_keys:
            if fk.referenced_table not in names:
                raise CopyError("Foreign key references a table outside the snapshot")
            referenced = next(t for t in tables if t.source.name == fk.referenced_table)
            if any(c.target_type == "BYTEA" and c.source.name in fk.referenced_columns for c in referenced.columns):
                raise CopyError("Invalid UTF-8 in a referenced foreign key column is unsupported")
    return tables


def _qualified(name: str, schema: str = "public", table_prefix: str = "") -> sql.Composed:
    return sql.SQL("{}.{}").format(sql.Identifier(schema), sql.Identifier(table_prefix + name))


def create_table_statement(table: PreparedTable, *, schema: str = "public", table_prefix: str = "") -> sql.Composed:
    declarations = []
    for column in table.columns:
        declaration = sql.SQL("{} {}").format(sql.Identifier(column.source.name), sql.SQL(column.target_type))
        if column.source.extra.lower() == "auto_increment":
            if column.target_type not in ("SMALLINT", "INTEGER", "BIGINT"):
                raise CopyError("Auto increment requires an integer column")
            declaration += sql.SQL(" GENERATED BY DEFAULT AS IDENTITY")
        elif column.default is not None:
            if column.default_expression:
                expression = ("CURRENT_TIMESTAMP::text" if column.target_type == "TEXT"
                              else "CURRENT_TIMESTAMP AT TIME ZONE 'UTC'")
                declaration += sql.SQL(" DEFAULT ({})").format(sql.SQL(expression))
            else:
                declaration += sql.SQL(" DEFAULT {}").format(sql.Literal(column.default))
        if not column.source.nullable:
            declaration += sql.SQL(" NOT NULL")
        declarations.append(declaration)
    return sql.SQL("CREATE TABLE {} ({})").format(_qualified(table.source.name, schema, table_prefix), sql.SQL(", ").join(declarations))


def _object_name(table: str, kind: str, source_name: str) -> str:
    # PostgreSQL index names are schema-wide and limited to 63 bytes.
    digest = hashlib.sha256((table + "\0" + kind + "\0" + source_name).encode()).hexdigest()[:24]
    return f"legacy_{kind}_{digest}"


def constraint_statements(table: PreparedTable, *, schema: str = "public", table_prefix: str = "") -> list[sql.Composed]:
    statements = []
    for index in table.source.indexes:
        columns = sql.SQL(", ").join(map(sql.Identifier, index.columns))
        name = sql.Identifier(_object_name(table.source.name, "pk" if index.primary else "idx", index.name))
        if index.primary:
            statement = sql.SQL("ALTER TABLE {} ADD CONSTRAINT {} PRIMARY KEY ({})").format(_qualified(table.source.name, schema, table_prefix), name, columns)
        else:
            statement = sql.SQL("CREATE {}INDEX {} ON {} ({})").format(sql.SQL("UNIQUE " if index.unique else ""), name, _qualified(table.source.name, schema, table_prefix), columns)
        statements.append(statement)
    return statements


def foreign_key_statements(table: PreparedTable, *, schema: str = "public", table_prefix: str = "") -> list[sql.Composed]:
    statements = []
    allowed = {"CASCADE", "RESTRICT", "NO ACTION", "SET NULL", "SET DEFAULT"}
    for fk in table.source.foreign_keys:
        if fk.on_update not in allowed or fk.on_delete not in allowed:
            raise CopyError("Unsupported foreign key action")
        statements.append(sql.SQL("ALTER TABLE {} ADD CONSTRAINT {} FOREIGN KEY ({}) REFERENCES {} ({}) ON UPDATE {} ON DELETE {}").format(
            _qualified(table.source.name, schema, table_prefix), sql.Identifier(_object_name(table.source.name, "fk", fk.name)),
            sql.SQL(", ").join(map(sql.Identifier, fk.columns)), _qualified(fk.referenced_table, schema, table_prefix),
            sql.SQL(", ").join(map(sql.Identifier, fk.referenced_columns)), sql.SQL(fk.on_update), sql.SQL(fk.on_delete)))
    return statements


def identity_next_value(table: PreparedTable, column_name: str) -> int:
    position = next(i for i, col in enumerate(table.columns) if col.source.name == column_name)
    maximum = max((row[position] for row in table.rows if row[position] is not None), default=0)
    return max(1, table.source.auto_increment or 1, maximum + 1)


def table_digest(table: PreparedTable, rows: Iterable[tuple[Any, ...]]) -> str:
    """Hash a sorted multiset of typed row hashes, retaining duplicate rows."""
    hashes = []
    for row in rows:
        values = []
        if len(row) != len(table.columns):
            raise CopyError("Verification row width mismatch")
        for column, value in zip(table.columns, row, strict=True):
            if value is None:
                values.append(["null"])
            elif column.target_type == "BYTEA":
                values.append(["bytes", bytes(value).hex()])
            elif column.target_type == "DOUBLE PRECISION":
                number = float(value)
                values.append(["float", "nan" if math.isnan(number) else number.hex()])
            elif column.target_type in ("SMALLINT", "INTEGER", "BIGINT"):
                values.append(["int", str(value)])
            elif column.target_type == "DATE":
                values.append(["date", _temporal(value, "date").isoformat()])
            elif column.target_type == "TIMESTAMP WITHOUT TIME ZONE":
                values.append(["timestamp", _temporal(value, "timestamp").isoformat(timespec="microseconds")])
            else:
                values.append(["text", value])
        encoded = json.dumps(values, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        hashes.append(hashlib.sha256(encoded).digest())
    return hashlib.sha256(b"".join(sorted(hashes))).hexdigest()


def postgres_connect_kwargs(url: str) -> dict[str, Any]:
    try:
        parsed = make_url(url)
        if parsed.drivername not in ("postgresql", "postgresql+psycopg") or not parsed.database:
            raise ValueError
        kwargs = {"dbname": parsed.database}
        for attribute in ("username", "password", "host", "port"):
            value = getattr(parsed, attribute)
            if value is not None:
                kwargs["user" if attribute == "username" else attribute] = value
        if any(key not in {"host", "port", "sslmode", "connect_timeout", "application_name"} for key in parsed.query):
            raise ValueError
        kwargs.update(parsed.query)
        return kwargs
    except Exception:
        raise CopyError("A valid PostgreSQL target URL is required") from None


def read_snapshot(*, database: str | None = None, socket: str | None = None,
                  user: str | None = None, password: str | None = None) -> Snapshot:
    """Read all base tables through one read-only MariaDB transaction."""
    import pymysql  # Optional migration extra; never required for app imports.

    database = database or os.environ.get("PYTHONCONTENT_LEGACY_DB_NAME", "biog")
    socket = socket or os.environ.get("PYTHONCONTENT_LEGACY_DB_SOCKET", "/Applications/XAMPP/xamppfiles/var/mysql/mysql.sock")
    user = user if user is not None else os.environ.get("PYTHONCONTENT_LEGACY_DB_USER", "root")
    password = password if password is not None else os.environ.get("PYTHONCONTENT_LEGACY_DB_PASSWORD", "")
    connection = pymysql.connect(unix_socket=socket, user=user, password=password, database=database,
                                 charset="utf8mb4", autocommit=True, connect_timeout=10, read_timeout=60)
    failed = False
    try:
        with connection.cursor(pymysql.cursors.DictCursor) as cursor:
            cursor.execute("SET SESSION time_zone = '+00:00'")
            cursor.execute("SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            cursor.execute("SET TRANSACTION READ ONLY")
            cursor.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT")
            cursor.execute("SELECT TABLE_NAME AS name, ENGINE AS engine, TABLE_TYPE AS table_type, AUTO_INCREMENT AS next_id FROM information_schema.TABLES WHERE TABLE_SCHEMA=%s ORDER BY TABLE_NAME", (database,))
            metadata = cursor.fetchall()
            if not metadata or any(t["table_type"] != "BASE TABLE" or t["engine"] != "InnoDB" for t in metadata):
                raise CopyError("Source must contain only InnoDB base tables")
            # Hold transaction-scoped metadata locks before reading definitions
            # so concurrent DDL cannot change them midway through the copy.
            for entry in metadata:
                cursor.execute(f"SELECT * FROM {mysql_identifier(entry['name'])} LIMIT 0")
            tables = []
            for entry in metadata:
                name = entry["name"]
                cursor.execute("SELECT COLUMN_NAME AS name, DATA_TYPE AS data_type, COLUMN_TYPE AS column_type, IS_NULLABLE AS nullable, COLUMN_DEFAULT AS default_value, EXTRA AS extra FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s ORDER BY ORDINAL_POSITION", (database, name))
                columns = tuple(Column(r["name"], r["data_type"], r["column_type"], r["nullable"] == "YES", r["default_value"], r["extra"]) for r in cursor.fetchall())
                cursor.execute("SELECT INDEX_NAME AS name, NON_UNIQUE AS non_unique, COLUMN_NAME AS column_name, SUB_PART AS prefix_length, INDEX_TYPE AS index_type FROM information_schema.STATISTICS WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s ORDER BY INDEX_NAME, SEQ_IN_INDEX", (database, name))
                grouped: dict[str, list[dict]] = {}
                for row in cursor.fetchall():
                    grouped.setdefault(row["name"], []).append(row)
                indexes = tuple(Index(index_name, tuple(r["column_name"] for r in entries), not entries[0]["non_unique"], index_name == "PRIMARY", tuple(r["prefix_length"] for r in entries), entries[0]["index_type"]) for index_name, entries in grouped.items())
                cursor.execute("SELECT k.CONSTRAINT_NAME AS name, k.COLUMN_NAME AS column_name, k.REFERENCED_TABLE_SCHEMA AS referenced_schema, k.REFERENCED_TABLE_NAME AS referenced_table, k.REFERENCED_COLUMN_NAME AS referenced_column, r.UPDATE_RULE AS on_update, r.DELETE_RULE AS on_delete FROM information_schema.KEY_COLUMN_USAGE k JOIN information_schema.REFERENTIAL_CONSTRAINTS r ON r.CONSTRAINT_SCHEMA=k.CONSTRAINT_SCHEMA AND r.TABLE_NAME=k.TABLE_NAME AND r.CONSTRAINT_NAME=k.CONSTRAINT_NAME WHERE k.TABLE_SCHEMA=%s AND k.TABLE_NAME=%s AND k.REFERENCED_TABLE_NAME IS NOT NULL ORDER BY k.CONSTRAINT_NAME,k.ORDINAL_POSITION", (database, name))
                grouped = {}
                for row in cursor.fetchall():
                    if row["referenced_schema"] != database:
                        raise CopyError("Cross-database foreign keys are unsupported")
                    grouped.setdefault(row["name"], []).append(row)
                foreign_keys = tuple(ForeignKey(key_name, tuple(r["column_name"] for r in entries), entries[0]["referenced_table"], tuple(r["referenced_column"] for r in entries), entries[0]["on_update"], entries[0]["on_delete"]) for key_name, entries in grouped.items())
                projection = ", ".join(mysql_identifier(c.name) for c in columns)
                # Text cells may contain invalid UTF-8 despite the declared
                # source charset. Capture original wire bytes before deciding
                # whether an entire text column must be preserved as BYTEA.
                connection.use_unicode = False
                try:
                    cursor.execute(f"SELECT {projection} FROM {mysql_identifier(name)}")
                    rows = tuple(tuple(row[c.name] for c in columns) for row in cursor.fetchall())
                finally:
                    connection.use_unicode = True
                tables.append(Table(name, columns, rows, indexes, foreign_keys, entry["next_id"]))
            return Snapshot(tuple(tables), database)
    except BaseException:
        failed = True
        raise
    finally:
        cleanup_failed = False
        for cleanup in (connection.rollback, connection.close):
            try:
                cleanup()
            except Exception:
                cleanup_failed = True
        if cleanup_failed and not failed:
            raise CopyError("Could not close the read-only source snapshot") from None


def assert_empty_target(connection: psycopg.Connection) -> None:
    # Namespace dependencies include operators, collations and text-search
    # objects as well as tables/functions. Include non-namespaced objects too.
    row = connection.execute("""
        SELECT EXISTS (
            SELECT 1 FROM pg_namespace
            WHERE nspname NOT IN ('public','information_schema') AND nspname !~ '^pg_'
            UNION ALL
            SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='public'
            UNION ALL
            SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
            WHERE n.nspname='public'
            UNION ALL
            SELECT 1 FROM pg_type t JOIN pg_namespace n ON n.oid=t.typnamespace
            WHERE n.nspname='public'
            UNION ALL
            SELECT 1 FROM pg_operator o JOIN pg_namespace n ON n.oid=o.oprnamespace
            WHERE n.nspname='public'
            UNION ALL
            SELECT 1 FROM pg_depend d JOIN pg_namespace n
            ON d.refclassid='pg_namespace'::regclass AND d.refobjid=n.oid
            WHERE n.nspname='public'
            UNION ALL
            SELECT 1 FROM pg_extension WHERE extname <> 'plpgsql'
            UNION ALL
            SELECT 1 FROM pg_event_trigger
            UNION ALL
            SELECT 1 FROM pg_foreign_server
            UNION ALL
            SELECT 1 FROM pg_foreign_data_wrapper
            UNION ALL
            SELECT 1 FROM pg_publication
            UNION ALL
            SELECT 1 FROM pg_subscription
            UNION ALL
            SELECT 1 FROM pg_largeobject_metadata
            UNION ALL
            SELECT 1 FROM pg_language WHERE lanname NOT IN ('internal','c','sql','plpgsql')
            UNION ALL
            SELECT 1 FROM pg_cast WHERE oid >= 16384
        )
    """).fetchone()
    if row[0]:
        raise CopyError("Target database must be empty of all user objects and schemas")


def verify_tables(connection: psycopg.Connection, tables: tuple[PreparedTable, ...], *, schema: str = "public", table_prefix: str = "") -> dict[str, dict[str, Any]]:
    results = {}
    for table in tables:
        projection = sql.SQL(", ").join(sql.Identifier(column.source.name) for column in table.columns)
        rows = connection.execute(sql.SQL("SELECT {} FROM {}").format(projection, _qualified(table.source.name, schema, table_prefix))).fetchall()
        expected = table_digest(table, table.rows)
        observed = table_digest(table, rows)
        if len(rows) != len(table.rows) or observed != expected:
            raise CopyError("PostgreSQL row count or multiset hash verification failed")
        results[table.source.name] = {"rows": len(rows), "source_sha256": expected, "target_sha256": observed}
    return results


def copy_into_empty_database(connection: psycopg.Connection, tables: tuple[PreparedTable, ...]) -> dict[str, dict[str, Any]]:
    """Caller controls the single transaction; any failure must roll it back."""
    connection.execute("SET LOCAL TIME ZONE 'UTC'")
    connection.execute("SELECT pg_advisory_xact_lock(831917414728)")
    assert_empty_target(connection)
    for table in tables:
        connection.execute(create_table_statement(table))
        if table.rows:
            projection = sql.SQL(", ").join(sql.Identifier(column.source.name) for column in table.columns)
            placeholders = sql.SQL(", ").join(sql.Placeholder() for _ in table.columns)
            statement = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(_qualified(table.source.name), projection, placeholders)
            with connection.cursor() as cursor:
                cursor.executemany(statement, table.rows)
    # Referenced keys must exist before adding any foreign keys.
    for table in tables:
        for statement in constraint_statements(table):
            connection.execute(statement)
    for table in tables:
        for statement in foreign_key_statements(table):
            connection.execute(statement)
        for column in table.columns:
            if column.source.extra.lower() == "auto_increment":
                connection.execute(sql.SQL("ALTER TABLE {} ALTER COLUMN {} RESTART WITH {}").format(
                    _qualified(table.source.name), sql.Identifier(column.source.name), sql.Literal(identity_next_value(table, column.source.name))))
    return verify_tables(connection, tables)


def _report(snapshot: Snapshot, tables: tuple[PreparedTable, ...]) -> dict[str, Any]:
    return {
        "source_database": snapshot.source_database, "snapshot_at": snapshot.captured_at,
        "table_count": len(tables), "row_count": sum(len(t.rows) for t in tables),
        "conversions": [conversion for table in tables for conversion in table.conversions],
        "constraints": {
            "primary_keys": sum(index.primary for table in tables for index in table.source.indexes),
            "unique_indexes": sum(index.unique and not index.primary for table in tables for index in table.source.indexes),
            "nonunique_indexes": sum(not index.unique and not index.primary for table in tables for index in table.source.indexes),
            "foreign_keys": sum(len(table.source.foreign_keys) for table in tables),
        },
        "tables": {table.source.name: {"rows": len(table.rows), "source_sha256": table_digest(table, table.rows)} for table in tables},
    }


def migrate(snapshot: Snapshot, target_url: str, *, apply: bool = False) -> dict[str, Any]:
    tables = prepare_snapshot(snapshot)
    kwargs = postgres_connect_kwargs(target_url)
    report = _report(snapshot, tables)
    report.update({"target_database": kwargs["dbname"], "applied": False})
    if not apply:
        return report
    admin_kwargs = {**kwargs, "dbname": "postgres"}
    # CREATE DATABASE cannot occur inside the table-copy transaction. On a later
    # failure, the newly created database is intentionally retained empty.
    with psycopg.connect(**admin_kwargs, autocommit=True) as admin:
        if not admin.execute("SELECT 1 FROM pg_database WHERE datname=%s", (kwargs["dbname"],)).fetchone():
            admin.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0 ENCODING 'UTF8'").format(sql.Identifier(kwargs["dbname"])))
    with psycopg.connect(**kwargs) as connection:
        report["tables"] = copy_into_empty_database(connection, tables)
    # An independent connection verifies the committed copy using the same
    # immutable source snapshot, without reading MariaDB a second time.
    with psycopg.connect(**kwargs) as connection:
        connection.execute("SET LOCAL TIME ZONE 'UTC'")
        report["tables"] = verify_tables(connection, tables)
    report.update({"applied": True, "verified_before_commit": True, "verified_after_reconnect": True,
                   "completed_at": datetime.now(timezone.utc).isoformat()})
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Read and validate the source without target writes (default)")
    mode.add_argument("--apply", action="store_true", help="Copy into an absent or empty PostgreSQL target")
    parser.add_argument("--report", default="docs/pythoncontent/biog-postgres-copy-report.json", help="JSON report path, written only after a successful --apply")
    args = parser.parse_args(argv)
    try:
        load_environment()
        snapshot = read_snapshot()
        target_url = os.environ.get("PYTHONCONTENT_DATABASE_URL", "postgresql+psycopg:///biog-dev")
        report = migrate(snapshot, target_url, apply=args.apply)
        if args.apply:
            path = Path(args.report)
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_name(path.name + ".tmp")
            temporary.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            temporary.replace(path)
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0
    except Exception as error:
        # Driver exceptions often embed parameters or SQL row contents. Only
        # utility-generated CopyErrors are safe to show to the terminal.
        detail = str(error) if isinstance(error, CopyError) else type(error).__name__
        print(f"Legacy database copy failed: {detail}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
