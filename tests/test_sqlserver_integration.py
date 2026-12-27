"""Runs the connector against a local SQL Server.

First run tests/sql/setup_test_db.sql, then set RPM_TEST_SQLSERVER, for example to
localhost\\SQLEXPRESS. The tests empty and refill tables in RPM_Connector_Test only.
"""
import os

import pyodbc
import pytest

from agent.connectors.sqlserver import SqlServerConnector, SqlServerSettings, open_connection
from agent.core.errors import ConnectorError
from agent.core.interfaces import Change, Column, TableSchema

SERVER = os.environ.get("RPM_TEST_SQLSERVER")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not SERVER, reason="RPM_TEST_SQLSERVER is not set"),
]
TABLES = {
    "device": ["device_id", "device_status"],
    "reading": ["site", "reading_no", "note"],
    "untracked": ["id"],
}


def connect_as_reader(settings):
    connection = open_connection(settings)
    connection.execute("EXECUTE AS LOGIN = 'rpm_connector_test_reader'")
    return connection


@pytest.fixture(scope="module")
def settings():
    pyodbc.pooling = False         # a pooled connection would keep the impersonation
    # The settings refuse any server except localhost when validation is off.
    return SqlServerSettings(SERVER, "RPM_Connector_Test", validate_certificate=False)


@pytest.fixture
def admin(settings):
    connection = open_connection(settings)
    assert connection.execute("SELECT DB_NAME()").fetchone()[0] == "RPM_Connector_Test"
    for table in TABLES:
        connection.execute(f"DELETE FROM dbo.{table}")
    yield connection
    connection.close()


@pytest.fixture
def connector(settings, admin):
    with SqlServerConnector(settings, TABLES, connect_as_reader) as connector:
        yield connector


def read_all(connector, table, key, limit):
    rows, after = [], None
    while page := connector.full_read(table, after, limit):
        rows += page
        after = {k: page[-1][k] for k in key}
    return rows


def test_describe_schema(connector):
    schema = connector.describe_schema()
    assert schema["device"] == TableSchema(
        {"device_id": Column("string(12)", "varchar(12)", False),
         "device_status": Column("string(10)", "varchar(10)", False),
         "row_ver": Column("rowversion", "timestamp", False)},
        ("device_id",))
    assert schema["reading"].key == ("site", "reading_no")
    assert schema["reading"].columns["note"] == Column("unicode_string(50)", "nvarchar(50)", True)


def test_describe_schema_includes_unconfigured_but_not_system_tables(settings, admin):
    system = admin.execute("SELECT name FROM sys.tables WHERE is_ms_shipped = 1").fetchall()
    with SqlServerConnector(settings, {"device": ["device_id"]}, connect_as_reader) as connector:
        found = set(connector.describe_schema())
    assert set(TABLES) <= found
    assert not found & {row[0] for row in system}


def test_text_key_pages_without_gaps_or_repeats(admin, connector):
    # Hyphens sort differently as varchar and nvarchar in this collation.
    ids = ["a-b", "ab", "a-c", "ac", "a", "a-", "aa", "a_b", "co-op", "coop", "con", "a'b"]
    for device_id in ids:
        admin.execute("INSERT dbo.device (device_id, device_status) VALUES (?, 'ok')", device_id)
    for limit in (1, 2, 5, 100):
        seen = [row["device_id"] for row in read_all(connector, "device", ["device_id"], limit)]
        assert len(seen) == len(ids) and set(seen) == set(ids)


def test_composite_key_pages_in_order(admin, connector):
    expected = [(site, n) for site in ("A", "B", "C") for n in range(1, 5)]
    for site, n in reversed(expected):
        admin.execute("INSERT dbo.reading (site, reading_no) VALUES (?, ?)", site, n)
    rows = read_all(connector, "reading", ["site", "reading_no"], 3)
    assert [(row["site"], row["reading_no"]) for row in rows] == expected


def test_insert_update_and_delete(admin, connector):
    admin.execute("INSERT dbo.reading (site, reading_no, note) VALUES ('A',1,'x'), ('A',2,'x')")
    position = connector.current_position()
    assert list(connector.changes_since("reading", position)) == []
    admin.execute("INSERT dbo.reading (site, reading_no, note) VALUES ('B', 1, 'new')")
    admin.execute("UPDATE dbo.reading SET note = 'changed' WHERE site = 'A' AND reading_no = 1")
    admin.execute("DELETE dbo.reading WHERE site = 'A' AND reading_no = 2")
    changes = sorted(connector.changes_since("reading", position), key=lambda c: c.operation)
    assert changes == [
        Change("D", {"site": "A", "reading_no": 2}, None),
        Change("I", {"site": "B", "reading_no": 1},
               {"site": "B", "reading_no": 1, "note": "new"}),
        Change("U", {"site": "A", "reading_no": 1},
               {"site": "A", "reading_no": 1, "note": "changed"}),
    ]


def test_other_calls_work_while_changes_are_read(admin, connector):
    position = connector.current_position()
    admin.execute("INSERT dbo.untracked SELECT TOP (10) ROW_NUMBER() OVER (ORDER BY object_id)"
                  " FROM sys.all_objects")
    admin.execute("INSERT dbo.reading (site, reading_no) SELECT 'A', id FROM dbo.untracked")
    changes = connector.changes_since("reading", position)
    next(changes)
    assert len(connector.full_read("untracked", None, 100)) == 10
    assert len(list(changes)) == 9


def test_expired_position(admin, connector):
    position = connector.current_position()
    admin.execute("INSERT dbo.reading (site, reading_no) VALUES ('A', 1)")
    assert connector.position_is_valid("reading", position)
    admin.execute("TRUNCATE TABLE dbo.reading")      # discards the table's change history
    assert not connector.position_is_valid("reading", position)
    with pytest.raises(ConnectorError, match="POSITION_EXPIRED"):
        list(connector.changes_since("reading", position))


def test_change_tracking_off(connector):
    with pytest.raises(ConnectorError, match="CT_NOT_ENABLED table=untracked"):
        connector.position_is_valid("untracked", connector.current_position())


def test_refuses_to_run_as_administrator(settings, admin):
    with SqlServerConnector(settings, TABLES) as connector:
        with pytest.raises(ConnectorError, match="WRITE_PERMISSION"):
            connector.describe_schema()


def test_refuses_an_account_that_can_write(settings, admin):
    admin.execute("GRANT UPDATE ON dbo.device TO rpm_connector_test_reader")
    try:
        with SqlServerConnector(settings, TABLES, connect_as_reader) as connector:
            with pytest.raises(ConnectorError, match="WRITE_PERMISSION"):
                connector.describe_schema()
    finally:
        admin.execute("REVOKE UPDATE ON dbo.device FROM rpm_connector_test_reader")
