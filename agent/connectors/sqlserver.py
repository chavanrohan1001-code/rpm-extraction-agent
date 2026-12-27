"""F-02, F-04: SQL Server implementation of Connector."""

import math
import re
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, TypeVar

import pyodbc

from agent.core.errors import ConnectorError
from agent.core.interfaces import Change, Column, Position, Row, TableSchema, Tracking

T = TypeVar("T")

ENGINE = "sqlserver"
_LOCALHOST = re.compile(r"localhost(\\[\w$]+)?(,\d+)?", re.IGNORECASE)
_READ_ONLY_PERMISSIONS = {"CONNECT", "SELECT", "SHOWPLAN", "UNMASK"}

_PERMISSIONS_SQL = """
SELECT permission_name FROM sys.fn_my_permissions(NULL, 'DATABASE')
UNION
SELECT p.permission_name
FROM sys.schemas AS s
CROSS APPLY sys.fn_my_permissions(QUOTENAME(s.name), 'SCHEMA') AS p
UNION
SELECT p.permission_name
FROM sys.objects AS o
CROSS APPLY sys.fn_my_permissions(
    QUOTENAME(SCHEMA_NAME(o.schema_id)) + '.' + QUOTENAME(o.name), 'OBJECT') AS p
WHERE o.type IN ('U', 'V', 'P') AND o.is_ms_shipped = 0
"""

_SNAPSHOT_SQL = "SELECT snapshot_isolation_state FROM sys.databases WHERE database_id = DB_ID()"

# SQL Server error number: (code, whether repeating the unit can help).
_NATIVE_ERRORS = {
    1205: ("DEADLOCK_DETECTED", True),
    3951: ("SNAPSHOT_TRANSACTION_FAILED", False),    # transaction did not start as a snapshot
    3952: ("SNAPSHOT_TRANSACTION_FAILED", False),    # snapshot isolation is not allowed
    3957: ("SNAPSHOT_TRANSACTION_FAILED", True),     # not allowed when the transaction started
    3958: ("SNAPSHOT_TRANSACTION_FAILED", True),     # row version no longer available
    3966: ("SNAPSHOT_TRANSACTION_FAILED", True),     # ended because tempdb was full
    3960: ("SNAPSHOT_CONFLICT", True),
    3961: ("SNAPSHOT_CONFLICT", True),               # table definition changed
}

# Sizes are carried over. A type that is not listed is unsupported, and fails its table.
_GENERAL_TYPES = {
    "bit": "boolean",
    "tinyint": "tinyint",
    "smallint": "short",
    "int": "integer",
    "bigint": "long",
    "decimal": "decimal",
    "numeric": "decimal",
    "real": "float",
    "float": "double",
    "varchar": "string",
    "char": "fixed_string",
    "nvarchar": "unicode_string",
    "nchar": "fixed_unicode_string",
    "date": "date",
    "time": "time",
    "datetime2": "datetime",
    "datetimeoffset": "datetime_offset",
    "timestamp": "rowversion",      # SQL Server's name for rowversion; it is not a date
}

# Alias types such as sysname are reported as their base type.
_SCHEMA_SQL = """
SELECT t.name, c.name, COALESCE(b.name, TYPE_NAME(c.user_type_id)),
       c.max_length, c.precision, c.scale, c.is_nullable, k.key_ordinal
FROM sys.tables AS t
JOIN sys.columns AS c ON c.object_id = t.object_id
LEFT JOIN sys.types AS b ON b.user_type_id = c.system_type_id
LEFT JOIN (
    SELECT ic.object_id, ic.column_id, ic.key_ordinal
    FROM sys.indexes AS i
    JOIN sys.index_columns AS ic ON ic.object_id = i.object_id AND ic.index_id = i.index_id
    WHERE i.is_primary_key = 1
) AS k ON k.object_id = c.object_id AND k.column_id = c.column_id
WHERE t.schema_id = SCHEMA_ID(?) AND t.is_ms_shipped = 0
ORDER BY t.name, c.column_id
"""


@dataclass(frozen=True)
class SqlServerSettings:
    server: str
    database: str
    schema: str = "dbo"
    driver: str = "ODBC Driver 18 for SQL Server"
    authentication: str = "windows"
    encrypt: str = "mandatory"
    validate_certificate: bool = True
    connect_timeout: int = 15
    query_timeout: int = 300
    attempts: int = 3
    backoff_seconds: float = 2.0

    def __post_init__(self) -> None:
        if self.encrypt not in ("mandatory", "strict"):
            raise ConnectorError("INSECURE_CONNECTION")
        # "is not True" so that a wrongly typed setting fails closed.
        if self.validate_certificate is not True and not _LOCALHOST.fullmatch(self.server):
            raise ConnectorError("INSECURE_CONNECTION")
        if self.authentication != "windows":
            raise ValueError("only windows authentication is supported")
        if self.attempts < 1:
            raise ValueError("attempts must be at least 1")

    def connection_string(self) -> str:
        parts = {
            "DRIVER": _odbc_value(self.driver),
            "SERVER": _odbc_value(self.server),
            "DATABASE": _odbc_value(self.database),
            "Trusted_Connection": "yes",
            "Encrypt": self.encrypt,
            "TrustServerCertificate": "no" if self.validate_certificate is True else "yes",
            "ApplicationIntent": "ReadOnly",
        }
        return ";".join(f"{name}={value}" for name, value in parts.items())


def open_connection(settings: SqlServerSettings) -> Any:
    return pyodbc.connect(settings.connection_string(), timeout=settings.connect_timeout,
                          autocommit=True)


class SqlServerConnector:
    """Reads the configured tables. Not thread-safe: use one connector per worker.

    `tables` maps each table name to its columns, both taken from classification.yaml.
    """

    def __init__(self, settings: SqlServerSettings, tables: Mapping[str, Sequence[str]],
                 connect: Callable[[SqlServerSettings], Any] = open_connection) -> None:
        self._settings = settings
        self._tables = {name: tuple(columns) for name, columns in tables.items()}
        self._connect = connect
        self._shared: Any = None
        self._schema: dict[str, TableSchema] | None = None

    def close(self) -> None:
        connection, self._shared = self._shared, None
        _close_quietly(connection)

    def __enter__(self) -> "SqlServerConnector":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    # Connector operations

    def describe_schema(self) -> dict[str, TableSchema]:
        rows = self._run(
            lambda c: c.execute(_SCHEMA_SQL, self._settings.schema).fetchall())
        self._schema = _schemas(rows)
        return dict(self._schema)

    def version_of(self, position: Position) -> int:
        return _version(position)

    @contextmanager
    def snapshot(self, max_seconds: float) -> Iterator["SqlServerSnapshot"]:
        """Open a snapshot transaction. Any failure ends it and closes the connection.

        Uses the shared connection, so do not call describe_schema() until it is closed.
        """
        deadline = time.monotonic() + max_seconds
        if self._schema is None:
            self.describe_schema()
        if self._shared is None:
            self._shared = self._open()
        connection, finished = self._shared, False
        snapshot = SqlServerSnapshot(self, connection, deadline)
        try:
            snapshot._begin()
            yield snapshot
            snapshot._end()
            connection.timeout = self._settings.query_timeout
            finished = True
        finally:
            if not finished:
                self.close()

    # Internals

    def _name(self, table: str) -> str:
        return f"{_quote(self._settings.schema)}.{_quote(table)}"

    def _table_schema(self, table: str) -> TableSchema:
        if table not in self._tables:
            raise ConnectorError("TABLE_NOT_FOUND")   # not configured, so do not echo the name
        schema = (self._schema or {}).get(table)
        if schema is None:
            raise ConnectorError("TABLE_NOT_FOUND", table)
        if not schema.key:
            raise ConnectorError("NO_KEY", table)
        return schema

    def _open(self) -> Any:
        connection = _translated(lambda: self._connect(self._settings), connecting=True)
        checked = False
        try:
            connection.timeout = self._settings.query_timeout
            _translated(lambda: _require_read_only(connection))
            checked = True
            return connection
        finally:
            if not checked:
                _close_quietly(connection)

    def _run(self, work: Callable[[Any], T]) -> T:
        """Run one statement on its own, with retries. Not for use inside a snapshot."""
        def on_connection() -> T:
            if self._shared is None:
                self._shared = self._open()
            return work(self._shared)

        attempt = 1
        while True:
            try:
                return _translated(on_connection)
            except ConnectorError as error:
                self.close()   # its state is unknown; the next call reconnects
                if not error.retryable or attempt >= self._settings.attempts:
                    raise
            time.sleep(self._settings.backoff_seconds * 2 ** (attempt - 1))
            attempt += 1


class SqlServerSnapshot:
    """Reads in one snapshot transaction. Create it with SqlServerConnector.snapshot()."""

    def __init__(self, connector: SqlServerConnector, connection: Any, deadline: float) -> None:
        self._connector = connector
        self._connection = connection
        self._deadline = deadline

    def tracking(self, table: str) -> Tracking:
        self._connector._table_schema(table)
        oldest, current = self._versions(table)
        return Tracking({"engine": ENGINE, "version": current}, current, oldest)

    def require_valid(self, table: str, position: Position) -> None:
        version = _version(position)
        self._connector._table_schema(table)
        oldest, current = self._versions(table)
        if not oldest <= version <= current:
            raise ConnectorError("POSITION_EXPIRED", table)

    def rows(self, table: str, after_key: Row | None, limit: int) -> list[Row]:
        schema, columns = self._readable(table, limit)
        where, values = _after_key(schema, after_key)
        found = self._fetch(
            f"SELECT TOP (?) {', '.join(map(_quote, columns))} FROM {self._connector._name(table)}"
            f"{where} ORDER BY {', '.join(map(_quote, schema.key))}", [limit, *values], table)
        return [dict(zip(columns, row)) for row in found]

    def row(self, table: str, key: Row) -> Row | None:
        schema, columns = self._readable(table)
        _require_key(schema, key)
        where = " AND ".join(_compare(schema, k, "=") for k in schema.key)
        found = self._fetch(
            f"SELECT {', '.join(map(_quote, columns))} FROM {self._connector._name(table)}"
            f" WHERE {where}", [key[k] for k in schema.key], table)
        return dict(zip(columns, found[0])) if found else None

    def changes(self, table: str, position: Position, after_key: Row | None,
                limit: int) -> list[Change]:
        version = _version(position)
        schema, columns = self._readable(table, limit)
        key, name = schema.key, self._connector._name(table)
        where, values = _after_key(schema, after_key, "CT.")
        selected = ["CT.SYS_CHANGE_OPERATION", "CT.SYS_CHANGE_VERSION", f"T.{_quote(key[0])}"]
        selected += [f"CT.{_quote(k)}" for k in key]
        selected += [f"T.{_quote(c)}" for c in columns]
        joined = " AND ".join(f"T.{_quote(k)} = CT.{_quote(k)}" for k in key)
        self.require_valid(table, position)
        found = self._fetch(
            f"SELECT TOP (?) {', '.join(selected)} FROM CHANGETABLE(CHANGES {name}, ?) AS CT "
            f"LEFT JOIN {name} AS T ON {joined}{where}"
            f" ORDER BY {', '.join(f'CT.{_quote(k)}' for k in key)}",
            [limit, version, *values], table)
        # Cleanup during the read could have removed changes before they were returned.
        self.require_valid(table, position)
        changes = []
        for operation, changed, current_key, *rest in found:
            deleted = operation == "D" or current_key is None
            changes.append(Change(
                "D" if deleted else operation, changed, dict(zip(key, rest)),
                None if deleted else dict(zip(columns, rest[len(key):]))))
        return changes

    # Internals

    def _begin(self) -> None:
        state = self._fetch(_SNAPSHOT_SQL)
        if not state or state[0][0] != 1:
            raise ConnectorError("SNAPSHOT_TRANSACTION_FAILED")   # its owner must turn it on
        self._execute("SET TRANSACTION ISOLATION LEVEL SNAPSHOT")
        self._execute("BEGIN TRANSACTION")

    def _end(self) -> None:
        self._execute("COMMIT TRANSACTION")
        self._execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")

    def _readable(self, table: str, limit: int = 1) -> tuple[TableSchema, tuple[str, ...]]:
        if limit < 1:
            raise ValueError("limit must be at least 1")
        schema, columns = self._connector._table_schema(table), self._connector._tables[table]
        if not set(schema.key) <= set(columns):
            raise ConnectorError("NO_KEY", table)   # the caller could not ask for the next page
        return schema, columns

    def _versions(self, table: str) -> tuple[int, int]:
        """The oldest valid version and the current one."""
        oldest = self._fetch("SELECT CHANGE_TRACKING_MIN_VALID_VERSION(OBJECT_ID(?))",
                             [self._connector._name(table)], table)[0][0]
        current = self._fetch("SELECT CHANGE_TRACKING_CURRENT_VERSION()", table=table)[0][0]
        if oldest is None or current is None:
            raise ConnectorError("CT_NOT_ENABLED", table)
        return oldest, current

    def _fetch(self, sql: str, values: Sequence[Any] = (), table: str | None = None) -> list[Any]:
        return self._timed(lambda: self._connection.execute(sql, *values).fetchall(), table)

    def _execute(self, sql: str) -> None:
        self._timed(lambda: self._connection.execute(sql))

    def _timed(self, work: Callable[[], T], table: str | None = None) -> T:
        self._require_time(table)
        left = max(1, math.ceil(self._deadline - time.monotonic()))      # 0 would mean no limit
        self._connection.timeout = min(self._connector._settings.query_timeout, left)
        try:
            result = _translated(work, table)
        except ConnectorError as error:
            if error.code != "QUERY_TIMEOUT":
                raise
            timeout = error
        else:
            self._require_time(table)
            return result
        self._require_time(table)      # the unit ran out of time, not only the query
        raise timeout

    def _require_time(self, table: str | None) -> None:
        if time.monotonic() >= self._deadline:
            raise ConnectorError("BATCH_TIMEOUT", table)


def _translated(work: Callable[[], T], table: str | None = None, *,
                connecting: bool = False) -> T:
    try:
        return work()
    except pyodbc.Error as error:
        coded = _coded(error, table, connecting)
    # Raised outside the handler so the driver error is not attached as context.
    raise coded


def _coded(error: pyodbc.Error, table: str | None, connecting: bool) -> ConnectorError:
    first = error.args[0] if error.args else None
    state = first if isinstance(first, str) and re.fullmatch(r"[0-9A-Z]{5}", first) else None
    text = " ".join(str(arg) for arg in error.args).lower()   # inspected, never reported
    retryable = False
    # Drivers write the number as "(1205) (SQLExecDirectW)".
    numbers = re.findall(r"\((\d+)\) \(sql", text)
    native = next((_NATIVE_ERRORS[int(n)] for n in numbers if int(n) in _NATIVE_ERRORS), None)
    if native:
        code, retryable = native
    elif state == "40001":
        code, retryable = "DEADLOCK_DETECTED", True
    elif state == "28000":
        code = "AUTH_FAILED"
    elif connecting and ("certificate" in text or "-21468930" in text):
        code = "CERTIFICATE_FAILED"
    elif (state or "").startswith("08") or state == "HYT01" or (connecting and state == "HYT00"):
        code, retryable = "CONNECTION_FAILED", True
    elif state == "HYT00":
        code, retryable = "QUERY_TIMEOUT", True
    else:
        code = "CONNECTION_FAILED" if connecting else "QUERY_FAILED"
    return ConnectorError(code, table, sqlstate=state, retryable=retryable)


def _require_read_only(connection: Any) -> None:
    if connection.execute("SELECT IS_SRVROLEMEMBER('sysadmin')").fetchone()[0] != 0:
        raise ConnectorError("WRITE_PERMISSION")
    held = {row[0] for row in connection.execute(_PERMISSIONS_SQL).fetchall()}
    if any(p not in _READ_ONLY_PERMISSIONS and not p.startswith("VIEW ") for p in held):
        raise ConnectorError("WRITE_PERMISSION")


def _version(position: Position) -> int:
    version = position.get("version")
    if position.get("engine") != ENGINE or type(version) is not int:
        raise ValueError("not a SQL Server change position")
    return version


def _compare(schema: TableSchema, column: str, operator: str, alias: str = "") -> str:
    """Compare a key column with a parameter.

    The value is cast to the column's type. Otherwise text is sent as nvarchar, which can
    sort differently from a varchar column and make paging skip rows.
    """
    return f"{alias}{_quote(column)} {operator} CAST(? AS {schema.columns[column].native_type})"


def _after_key(schema: TableSchema, after_key: Row | None,
               alias: str = "") -> tuple[str, list[Any]]:
    """Build WHERE (a > ?) OR (a = ? AND b > ?) and so on. Empty for the first page."""
    if after_key is None:
        return "", []
    _require_key(schema, after_key)
    branches, values = [], []
    for i, last in enumerate(schema.key):
        terms = [_compare(schema, k, "=", alias) for k in schema.key[:i]]
        terms.append(_compare(schema, last, ">", alias))
        branches.append(f"({' AND '.join(terms)})")
        values += [after_key[k] for k in schema.key[:i + 1]]
    return f" WHERE {' OR '.join(branches)}", values


def _require_key(schema: TableSchema, key: Row) -> None:
    if set(key) != set(schema.key):
        raise ValueError("the key must hold exactly the key columns")


def _schemas(rows: Sequence[Sequence[Any]]) -> dict[str, TableSchema]:
    """Build the schema of each table from the rows of _SCHEMA_SQL."""
    columns: dict[str, dict[str, Column]] = {}
    keys: dict[str, list[tuple[int, str]]] = {}
    for table, name, base, length, precision, scale, nullable, ordinal in rows:
        native = _full_type(base, length, precision, scale)
        columns.setdefault(table, {})[name] = Column(
            _general_type(native), native, None if nullable is None else bool(nullable))
        if ordinal:
            keys.setdefault(table, []).append((ordinal, name))
    return {table: TableSchema(found, tuple(name for _, name in sorted(keys.get(table, []))))
            for table, found in columns.items()}


def _general_type(native: str) -> str | None:
    base, bracket, size = native.partition("(")
    general = _GENERAL_TYPES.get(base)
    return general and general + bracket + size


def _full_type(base: str, length: int, precision: int, scale: int) -> str:
    if base in ("char", "varchar", "binary", "varbinary"):
        return f"{base}({'max' if length == -1 else length})"
    if base in ("nchar", "nvarchar"):
        return f"{base}({'max' if length == -1 else length // 2})"
    if base in ("decimal", "numeric"):
        return f"{base}({precision},{scale})"
    if base in ("datetime2", "datetimeoffset", "time"):
        return f"{base}({scale})"
    return base


def _quote(identifier: str) -> str:
    return "[" + identifier.replace("]", "]]") + "]"


def _odbc_value(value: str) -> str:
    return "{" + value.replace("}", "}}") + "}"


def _close_quietly(connection: Any) -> None:
    if connection is not None:
        try:
            connection.close()
        except pyodbc.Error:
            pass   # already broken; nothing left to release
