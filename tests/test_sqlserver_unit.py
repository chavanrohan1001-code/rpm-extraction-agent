import traceback

import pyodbc
import pytest

from agent.config.loader import _COLUMN_TYPE
from agent.connectors import sqlserver
from agent.connectors.sqlserver import SqlServerConnector, SqlServerSettings
from agent.core.errors import ConnectorError
from agent.core.interfaces import Change, Column, TableSchema, Tracking

TABLES = {"visit": ["site", "visit_no", "note"], "log": ["message"]}
# table, column, type, max_length, precision, scale, nullable, key ordinal
SCHEMA_ROWS = [
    ("log", "message", "nvarchar", -1, 0, 0, True, None),
    ("other", "id", "int", 4, 10, 0, False, 1),
    ("visit", "visit_no", "int", 4, 10, 0, False, 2),
    ("visit", "site", "varchar", 12, 0, 0, False, 1),
    ("visit", "note", "nvarchar", 100, 0, 0, True, None),
    ("visit", "added_later", "decimal", 9, 10, 2, None, None),
]
POSITION = {"engine": "sqlserver", "version": 5}


class Result:
    def __init__(self, rows):
        self.rows = list(rows)

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0]


class Server:
    """Stands in for SQL Server. Each answer is a list of rows or an exception to raise."""

    def __init__(self):
        self.answers = {
            "IS_SRVROLEMEMBER": [(0,)],
            "fn_my_permissions": [("CONNECT",), ("SELECT",), ("VIEW CHANGE TRACKING",)],
            "sys.columns": SCHEMA_ROWS,
            "MIN_VALID_VERSION": [(1,)],
            "CURRENT_VERSION": [(9,)],
            "CHANGETABLE": [],
            "SELECT TOP": [],
            "snapshot_isolation_state": [(1,)],
            "TRANSACTION": [],
            "WHERE [site] = ": [],
        }
        self.failures = {}         # fragment -> exceptions to raise first
        self.connect_failures = []
        self.calls = []
        self.opened = self.closed = 0

    def connect(self, settings):
        self.opened += 1
        if self.connect_failures:
            raise self.connect_failures.pop(0)
        return Connection(self)

    def ran(self, fragment):
        return [(sql, values) for sql, values in self.calls if fragment in sql]


class Connection:
    timeout = 0

    def __init__(self, server):
        self.server = server

    def execute(self, sql, *values):
        self.server.calls.append((sql, values))
        for fragment, answer in self.server.answers.items():
            if fragment in sql:
                if self.server.failures.get(fragment):
                    raise self.server.failures[fragment].pop(0)
                return Result(answer)
        raise AssertionError(f"unexpected SQL: {sql}")

    def close(self):
        self.server.closed += 1


def rows(connector, table="visit", after_key=None, limit=1):
    with connector.snapshot(900) as snapshot:
        return snapshot.rows(table, after_key, limit)


def changes(connector, after_key=None, limit=10):
    with connector.snapshot(900) as snapshot:
        return snapshot.changes("visit", POSITION, after_key, limit)


def transactions(server):
    return [sql for sql, _ in server.ran("TRANSACTION")]


BEGUN = ["SET TRANSACTION ISOLATION LEVEL SNAPSHOT", "BEGIN TRANSACTION"]
ENDED = ["COMMIT TRANSACTION", "SET TRANSACTION ISOLATION LEVEL READ COMMITTED"]


@pytest.fixture
def waits(monkeypatch):
    waits = []
    monkeypatch.setattr(sqlserver.time, "sleep", waits.append)
    return waits


@pytest.fixture
def server(waits):
    return Server()


@pytest.fixture
def connector(server):
    return SqlServerConnector(SqlServerSettings("db.example", "Source"), TABLES, server.connect)


def dropped():
    return pyodbc.OperationalError("08S01", "[08S01] link failure SECRET-VALUE")


# Settings

@pytest.mark.parametrize("name", ["localhost", "LOCALHOST", r"localhost\SQLEXPRESS",
                                  "localhost,1433"])
def test_certificate_check_can_be_off_for_localhost(name):
    text = SqlServerSettings(name, "Source", validate_certificate=False).connection_string()
    assert "TrustServerCertificate=yes" in text
    assert "Encrypt=mandatory" in text


@pytest.mark.parametrize("name", ["db.example", "localhost.example", "127.0.0.1", "",
                                  "localhost;SERVER=db.example", "localhost\n"])
def test_certificate_check_cannot_be_off_elsewhere(name):
    with pytest.raises(ConnectorError) as caught:
        SqlServerSettings(name, "Source", validate_certificate=False)
    assert caught.value.code == "INSECURE_CONNECTION"


def test_wrongly_typed_certificate_setting_fails_closed():
    with pytest.raises(ConnectorError):
        SqlServerSettings("db.example", "Source", validate_certificate="false")


@pytest.mark.parametrize("encrypt", ["no", "optional", "", False])
def test_encryption_cannot_be_turned_off(encrypt):
    with pytest.raises(ConnectorError) as caught:
        SqlServerSettings("localhost", "Source", encrypt=encrypt)
    assert caught.value.code == "INSECURE_CONNECTION"


def test_connection_string_values_are_escaped():
    text = SqlServerSettings("db.example", "x};Encrypt=no").connection_string()
    assert "DATABASE={x}};Encrypt=no}" in text
    assert "TrustServerCertificate=no" in text


# Read-only check

@pytest.mark.parametrize("permission", ["INSERT", "UPDATE", "DELETE", "ALTER", "CONTROL",
                                        "EXECUTE", "CREATE TABLE", "SOMETHING NEW"])
def test_refuses_account_with_more_than_read(server, connector, permission):
    server.answers["fn_my_permissions"].append((permission,))
    with pytest.raises(ConnectorError) as caught:
        rows(connector)
    assert caught.value.code == "WRITE_PERMISSION"
    assert not server.ran("SELECT TOP")
    assert (server.opened, server.closed) == (1, 1)


@pytest.mark.parametrize("answer", [1, None])
def test_refuses_sysadmin_or_unknown(server, connector, answer):
    server.answers["IS_SRVROLEMEMBER"] = [(answer,)]
    with pytest.raises(ConnectorError) as caught:
        connector.describe_schema()
    assert caught.value.code == "WRITE_PERMISSION"


# Schema

def test_describe_schema_reports_all_tables_columns_and_key_order(connector):
    assert connector.describe_schema() == {
        "log": TableSchema({"message": Column("unicode_string(max)", "nvarchar(max)", True)}, ()),
        "other": TableSchema({"id": Column("integer", "int", False)}, ("id",)),
        "visit": TableSchema({
            "visit_no": Column("integer", "int", False),
            "site": Column("string(12)", "varchar(12)", False),
            "note": Column("unicode_string(50)", "nvarchar(50)", True),
            "added_later": Column("decimal(10,2)", "decimal(10,2)", None),
        }, ("site", "visit_no")),
    }


@pytest.mark.parametrize("native, general", [
    ("datetime2(0)", "datetime(0)"), ("timestamp", "rowversion"), ("char(3)", "fixed_string(3)"),
    ("numeric(5,2)", "decimal(5,2)"), ("datetime", None), ("money", None), ("xml", None),
])
def test_general_type(native, general):
    assert sqlserver._general_type(native) == general


@pytest.mark.parametrize("base", sqlserver._GENERAL_TYPES)
def test_every_general_type_can_be_written_in_the_yaml(base):
    general = sqlserver._general_type(sqlserver._full_type(base, 8, 5, 2))
    assert _COLUMN_TYPE.fullmatch(general)


def test_missing_table_is_left_out_and_fails_only_when_read(server):
    connector = SqlServerConnector(SqlServerSettings("db.example", "Source"),
                                   {**TABLES, "gone": ["id"]}, server.connect)
    assert "gone" not in connector.describe_schema()
    rows(connector)
    with pytest.raises(ConnectorError, match="TABLE_NOT_FOUND table=gone"):
        rows(connector, "gone")


def test_unconfigured_table_is_refused_without_reading_it(server, connector):
    with pytest.raises(ConnectorError) as caught:
        rows(connector, "other")
    assert str(caught.value) == "TABLE_NOT_FOUND"
    assert not server.ran("SELECT TOP")


def test_table_without_key_is_refused(connector):
    with pytest.raises(ConnectorError, match="NO_KEY table=log"):
        rows(connector, "log")


# Rows

def test_first_page_selects_only_listed_columns(server, connector):
    server.answers["SELECT TOP"] = [("A", 1, "n")]
    assert rows(connector, limit=7) == [{"site": "A", "visit_no": 1, "note": "n"}]
    assert server.ran("SELECT TOP") == [(
        "SELECT TOP (?) [site], [visit_no], [note] FROM [dbo].[visit]"
        " ORDER BY [site], [visit_no]", (7,))]


def test_next_page_uses_whole_composite_key(server, connector):
    rows(connector, after_key={"visit_no": 3, "site": "A"}, limit=7)
    sql, values = server.ran("SELECT TOP")[0]
    assert ("WHERE ([site] > CAST(? AS varchar(12))) OR "
            "([site] = CAST(? AS varchar(12)) AND [visit_no] > CAST(? AS int))") in sql
    assert values == (7, "A", "A", 3)


def test_partial_key_and_bad_limit_are_refused(connector):
    with pytest.raises(ValueError):
        rows(connector, after_key={"site": "A"})
    with pytest.raises(ValueError):
        rows(connector, limit=0)


def test_one_row_is_read_by_its_whole_key(server, connector):
    with connector.snapshot(900) as snapshot:
        assert snapshot.row("visit", {"visit_no": 3, "site": "A"}) is None
        server.answers["WHERE [site] = "] = [("A", 3, "n")]
        found = snapshot.row("visit", {"visit_no": 3, "site": "A"})
    assert found == {"site": "A", "visit_no": 3, "note": "n"}
    assert server.ran("WHERE [site] = ")[0] == (
        "SELECT [site], [visit_no], [note] FROM [dbo].[visit]"
        " WHERE [site] = CAST(? AS varchar(12)) AND [visit_no] = CAST(? AS int)", ("A", 3))


def test_identifiers_are_quoted(server):
    server.answers["sys.columns"] = [("a]b", "c]d", "int", 4, 10, 0, False, 1)]
    connector = SqlServerConnector(SqlServerSettings("db.example", "Source"),
                                   {"a]b": ["c]d"]}, server.connect)
    rows(connector, "a]b")
    assert "[c]]d] FROM [dbo].[a]]b]" in server.ran("SELECT TOP")[0][0]


# Changes

def test_tracking(server, connector):
    with connector.snapshot(900) as snapshot:
        found = snapshot.tracking("visit")
        assert found == Tracking({"engine": "sqlserver", "version": 9}, 9, 1)
        assert connector.version_of(found.position) == 9
    server.answers["CURRENT_VERSION"] = [(None,)]
    with pytest.raises(ConnectorError, match="CT_NOT_ENABLED"):
        with connector.snapshot(900) as snapshot:
            snapshot.tracking("visit")


@pytest.mark.parametrize("version, valid", [(0, False), (1, True), (9, True), (10, False)])
def test_require_valid(connector, version, valid):
    position = {"engine": "sqlserver", "version": version}
    if valid:
        with connector.snapshot(900) as snapshot:
            snapshot.require_valid("visit", position)
    else:
        with pytest.raises(ConnectorError, match="POSITION_EXPIRED table=visit"):
            with connector.snapshot(900) as snapshot:
                snapshot.require_valid("visit", position)


def test_change_tracking_off_is_an_error(server, connector):
    server.answers["MIN_VALID_VERSION"] = [(None,)]
    with pytest.raises(ConnectorError, match="CT_NOT_ENABLED table=visit"):
        changes(connector)


def test_position_from_another_engine_is_refused(connector):
    with pytest.raises(ValueError):
        with connector.snapshot(900) as snapshot:
            snapshot.require_valid("visit", {"engine": "mysql", "version": 5})


def test_changes(server, connector):
    server.answers["CHANGETABLE"] = [
        ("I", 6, "A", "A", 1, "A", 1, "new"),
        ("D", 7, None, "A", 2, None, None, None),
        ("U", 8, None, "A", 3, None, None, None),      # no current row
    ]
    assert changes(connector) == [
        Change("I", 6, {"site": "A", "visit_no": 1}, {"site": "A", "visit_no": 1, "note": "new"}),
        Change("D", 7, {"site": "A", "visit_no": 2}, None),
        Change("D", 8, {"site": "A", "visit_no": 3}, None),
    ]
    assert server.ran("CHANGETABLE")[0][1] == (10, 5)


def test_changes_are_paged_by_the_changed_key(server, connector):
    # A deleted row has no key in the table, so paging must use CT and not T.
    changes(connector, {"site": "A", "visit_no": 3}, 7)
    sql, values = server.ran("CHANGETABLE")[0]
    assert sql.endswith(
        " WHERE (CT.[site] > CAST(? AS varchar(12))) OR "
        "(CT.[site] = CAST(? AS varchar(12)) AND CT.[visit_no] > CAST(? AS int))"
        " ORDER BY CT.[site], CT.[visit_no]")
    assert values == (7, 5, "A", "A", 3)


def test_expired_position_reads_nothing(server, connector):
    server.answers["MIN_VALID_VERSION"] = [(6,)]
    with pytest.raises(ConnectorError, match="POSITION_EXPIRED"):
        changes(connector)
    assert not server.ran("CHANGETABLE")


def test_position_expiring_during_the_read_fails(server, connector, monkeypatch):
    original = Connection.execute

    def execute(self, sql, *values):
        if "CHANGETABLE" in sql:
            server.answers["MIN_VALID_VERSION"] = [(6,)]
        return original(self, sql, *values)
    monkeypatch.setattr(Connection, "execute", execute)
    with pytest.raises(ConnectorError, match="POSITION_EXPIRED"):
        changes(connector)


def test_rows_and_keys_are_not_in_a_repr():
    assert "SECRET" not in repr(Change("I", 1, {"id": "SECRET"}, {"id": "SECRET"}))


# Snapshot

def test_reads_happen_inside_the_transaction(server, connector):
    rows(connector)
    order = [sql for sql, _ in server.calls if "TRANSACTION" in sql or "SELECT TOP" in sql]
    assert order[:2] == BEGUN and order[3:] == ENDED and "SELECT TOP" in order[2]
    rows(connector)
    assert (server.opened, server.closed) == (1, 0)     # the connection is reused


@pytest.mark.parametrize("answer", [[(0,)], [(2,)], []])
def test_snapshot_isolation_must_be_on(server, connector, answer):
    server.answers["snapshot_isolation_state"] = answer
    with pytest.raises(ConnectorError) as caught:
        rows(connector)
    assert caught.value.code == "SNAPSHOT_TRANSACTION_FAILED" and not caught.value.retryable
    assert transactions(server) == [] and server.closed == 1


def test_any_error_ends_the_transaction_by_closing_the_connection(server, connector):
    with pytest.raises(KeyError):
        with connector.snapshot(900):
            raise KeyError
    assert transactions(server) == BEGUN
    assert (server.opened, server.closed) == (1, 1)


def test_time_limit_covers_every_read(server, connector, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(sqlserver.time, "monotonic", lambda: now[0])
    with pytest.raises(ConnectorError, match="BATCH_TIMEOUT table=visit"):
        with connector.snapshot(60) as snapshot:
            snapshot.rows("visit", None, 1)
            assert connector._shared.timeout == 60      # less than the usual query timeout
            now[0] = 160.0
            snapshot.rows("visit", None, 1)
    assert len(server.ran("SELECT TOP")) == 1


# Failures

def test_schema_read_is_retried_on_a_new_connection(server, connector, waits):
    server.failures["sys.columns"] = [dropped(), dropped()]
    assert "visit" in connector.describe_schema()
    assert waits == [2.0, 4.0]
    assert server.opened == 3


def test_schema_read_gives_up_after_three_attempts(server, connector, waits):
    server.failures["sys.columns"] = [dropped() for _ in range(5)]
    with pytest.raises(ConnectorError) as caught:
        connector.describe_schema()
    assert caught.value.code == "CONNECTION_FAILED"
    assert len(server.ran("sys.columns")) == 3
    assert waits == [2.0, 4.0]


def test_nothing_is_retried_inside_a_snapshot(server, connector, waits):
    # A repeated statement would run outside the snapshot that was lost.
    server.failures["SELECT TOP"] = [dropped()]
    with pytest.raises(ConnectorError) as caught:
        rows(connector)
    assert caught.value.code == "CONNECTION_FAILED" and caught.value.retryable
    assert (waits, server.closed) == ([], 1)
    assert rows(connector) == []
    assert server.opened == 2


@pytest.mark.parametrize("state, number, code, retryable", [
    ("40001", 1205, "DEADLOCK_DETECTED", True),
    ("42000", 3961, "SNAPSHOT_CONFLICT", True),
    ("42000", 3952, "SNAPSHOT_TRANSACTION_FAILED", False),
    ("HY000", 3958, "SNAPSHOT_TRANSACTION_FAILED", True),
    ("42000", 9999, "QUERY_FAILED", False),
])
def test_server_errors_are_told_apart(server, connector, state, number, code, retryable):
    server.failures["SELECT TOP"] = [pyodbc.ProgrammingError(
        state, f"[{state}] [Microsoft][ODBC Driver 18 for SQL Server][SQL Server]"
               f"SECRET-VALUE (3) ({number}) (SQLExecDirectW)")]
    with pytest.raises(ConnectorError) as caught:
        rows(connector)
    assert (caught.value.code, caught.value.retryable) == (code, retryable)
    assert "SECRET-VALUE" not in str(caught.value)


@pytest.mark.parametrize("state, text, code", [
    ("28000", "Login failed", "AUTH_FAILED"),
    ("08001", "SSL Provider: The certificate chain was not trusted", "CERTIFICATE_FAILED"),
])
def test_login_and_certificate_failures_are_not_retried(server, connector, waits, state, text,
                                                        code):
    server.connect_failures = [pyodbc.OperationalError(state, text)]
    with pytest.raises(ConnectorError) as caught:
        connector.describe_schema()
    assert caught.value.code == code
    assert (server.opened, waits) == (1, [])


def test_query_timeout_can_be_retried(server, connector):
    server.failures["SELECT TOP"] = [pyodbc.OperationalError("HYT00", "timeout")]
    with pytest.raises(ConnectorError) as caught:
        rows(connector)
    assert caught.value.code == "QUERY_TIMEOUT" and caught.value.retryable


def test_errors_never_carry_driver_text(server, connector):
    server.failures["SELECT TOP"] = [pyodbc.DataError("22018", "bad value SECRET-VALUE")]
    with pytest.raises(ConnectorError) as caught:
        rows(connector)
    assert str(caught.value) == "QUERY_FAILED table=visit sqlstate=22018"
    assert caught.value.__context__ is None and caught.value.__cause__ is None
    assert "SECRET-VALUE" not in "".join(traceback.format_exception(caught.value))
