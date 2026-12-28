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
from agent.core.schedule import run_extraction
from tests import fakes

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
DEVICES = ["a-b", "ab", "a-c", "ac", "a", "a-", "aa", "a_b", "co-op", "coop", "con", "a'b"]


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
    with connector.snapshot(60) as snapshot:
        while page := snapshot.rows(table, after, limit):
            rows += page
            after = {k: page[-1][k] for k in key}
    return rows


def position_of(connector, table):
    with connector.snapshot(60) as snapshot:
        return snapshot.tracking(table).position


def changes_since(connector, table, position, limit=100):
    """Every page in its own snapshot, as the pipeline reads them."""
    changes, after = [], None
    while True:
        with connector.snapshot(60) as snapshot:
            page = snapshot.changes(table, position, after, limit)
        changes += page
        if len(page) < limit:
            return changes
        after = page[-1].key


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
    ids = DEVICES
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
    position = position_of(connector, "reading")
    assert changes_since(connector, "reading", position) == []
    admin.execute("INSERT dbo.reading (site, reading_no, note) VALUES ('B', 1, 'new')")
    admin.execute("UPDATE dbo.reading SET note = 'changed' WHERE site = 'A' AND reading_no = 1")
    admin.execute("DELETE dbo.reading WHERE site = 'A' AND reading_no = 2")
    start = connector.version_of(position)
    assert changes_since(connector, "reading", position) == [
        Change("U", start + 2, {"site": "A", "reading_no": 1},
               {"site": "A", "reading_no": 1, "note": "changed"}),
        Change("D", start + 3, {"site": "A", "reading_no": 2}, None),
        Change("I", start + 1, {"site": "B", "reading_no": 1},
               {"site": "B", "reading_no": 1, "note": "new"}),
    ]


def test_changes_with_text_keys_page_without_gaps_or_repeats(admin, connector):
    for device_id in DEVICES:
        admin.execute("INSERT dbo.device (device_id, device_status) VALUES (?, 'ok')", device_id)
    position = position_of(connector, "device")
    admin.execute("UPDATE dbo.device SET device_status = 'new' WHERE device_id <> 'ab'")
    admin.execute("DELETE dbo.device WHERE device_id IN ('a-', 'coop')")
    for limit in (1, 2, 5, 100):
        seen = [c.key["device_id"] for c in changes_since(connector, "device", position, limit)]
        assert sorted(seen) == sorted(set(DEVICES) - {"ab"})


def test_snapshot_does_not_see_later_changes(admin, connector):
    admin.execute("INSERT dbo.reading (site, reading_no, note) VALUES ('A',1,'x'), ('A',2,'x')")
    with connector.snapshot(60) as snapshot:
        before = snapshot.tracking("reading")
        assert snapshot.row("reading", {"site": "A", "reading_no": 1})["note"] == "x"
        admin.execute("UPDATE dbo.reading SET note = 'later' WHERE reading_no = 1")
        admin.execute("DELETE dbo.reading WHERE reading_no = 2")
        assert [row["note"] for row in snapshot.rows("reading", None, 10)] == ["x", "x"]
        assert snapshot.changes("reading", before.position, None, 10) == []
        assert snapshot.tracking("reading").version == before.version
    # The next unit, with the same position, sees both.
    assert [c.operation for c in changes_since(connector, "reading", before.position)] == [
        "U", "D"]


def test_pipeline_extracts_from_sql_server(settings, admin):
    columns = {"site": "string(10)", "reading_no": "integer", "note": "unicode_string(50)",
               "isDeleted": "boolean"}
    table = {"mode": "change_tracking", "key": ["site", "reading_no"], "depends_on": [],
             "columns": {name: {"type": kind, "nullable": name == "note", "class": "operational",
                                "action": "keep"} for name, kind in columns.items()}}
    config = fakes.make_config(tables={"reading": table})
    clock, state, output = fakes.Clock(), fakes.State(), fakes.Output()
    output.commit = lambda unit: committed.extend(output.staged.pop(unit.unit_id))

    def run():
        committed.clear()
        report = run_extraction(
            config, lambda: SqlServerConnector(settings, {"reading": columns}, connect_as_reader),
            output, state, fakes.Tokens(), fakes.Identities(), clock.now)
        assert report.exit_code == 0
        return [(r.source_operation, r.record_key["reading_no"], r.is_deleted) for r in committed]

    committed = []
    for number in range(1, 6):
        admin.execute("INSERT dbo.reading (site, reading_no) VALUES ('A', ?)", number)
    assert run() == [(None, n, False) for n in range(1, 6)]
    assert run() == []
    admin.execute("UPDATE dbo.reading SET isDeleted = 1 WHERE reading_no = 2")
    admin.execute("DELETE dbo.reading WHERE reading_no = 3")
    admin.execute("INSERT dbo.reading (site, reading_no) VALUES ('A', 6)")
    assert run() == [("UPDATE", 2, True), ("DELETE", 3, None), ("INSERT", 6, False)]


def test_expired_position(admin, connector):
    position = position_of(connector, "reading")
    admin.execute("INSERT dbo.reading (site, reading_no) VALUES ('A', 1)")
    assert len(changes_since(connector, "reading", position)) == 1
    admin.execute("TRUNCATE TABLE dbo.reading")      # discards the table's change history
    with pytest.raises(ConnectorError, match="POSITION_EXPIRED"):
        changes_since(connector, "reading", position)


def test_change_tracking_off(connector):
    with pytest.raises(ConnectorError, match="CT_NOT_ENABLED table=untracked"):
        position_of(connector, "untracked")


def test_table_changed_during_a_snapshot(admin, connector):
    try:
        with pytest.raises(ConnectorError) as caught:
            with connector.snapshot(60) as snapshot:
                snapshot.rows("device", None, 1)
                admin.execute("ALTER TABLE dbo.reading ADD extra int NULL")
                snapshot.rows("reading", None, 1)
        assert caught.value.code == "SNAPSHOT_CONFLICT"
        assert read_all(connector, "reading", ["site", "reading_no"], 1) == []
    finally:
        admin.execute("ALTER TABLE dbo.reading DROP COLUMN IF EXISTS extra")


def test_snapshot_isolation_off(admin, connector):
    connector.describe_schema()
    admin.execute("ALTER DATABASE RPM_Connector_Test SET ALLOW_SNAPSHOT_ISOLATION OFF")
    try:
        with pytest.raises(ConnectorError) as caught:
            position_of(connector, "reading")
        assert caught.value.code == "SNAPSHOT_TRANSACTION_FAILED"
        assert not caught.value.retryable
    finally:
        admin.execute("ALTER DATABASE RPM_Connector_Test SET ALLOW_SNAPSHOT_ISOLATION ON")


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
