"""F-04, a whole run: window, order, concurrency, alerts and exit codes."""
import json
import threading
from datetime import datetime, timezone

import pytest

from agent.config.loader import WindowConfig
from agent.core.errors import ConnectorError
from agent.core.interfaces import TableSchema
from agent.core.pipeline import TableResult, TableStatus
from agent.core.schedule import Window, exit_code
from tests import fakes
from tests.fakes import CLOSED_AT, SECRET

S = TableStatus


def statuses(report):
    return {name: result.status for name, result in report.tables.items()}


@pytest.mark.parametrize("start, end, zone, hour, minute, is_open", [
    ("22:00", "04:00", "Asia/Kolkata", 16, 30, True),       # 22:00 there
    ("22:00", "04:00", "Asia/Kolkata", 16, 29, False),
    ("22:00", "04:00", "Asia/Kolkata", 22, 29, True),       # 03:59
    ("22:00", "04:00", "Asia/Kolkata", 22, 30, False),
    ("02:00", "06:00", "UTC", 2, 0, True),
    ("02:00", "06:00", "UTC", 6, 0, False),
    ("02:00", "06:00", "UTC", 1, 59, False),
])
def test_fr11_window(start, end, zone, hour, minute, is_open):
    window = Window(WindowConfig(start=start, end=end, timezone=zone))
    assert window.is_open(datetime(2030, 1, 1, hour, minute, tzinfo=timezone.utc)) is is_open


def test_closed_window_does_not_open_a_connection(world):
    world.clock.at = CLOSED_AT
    report = world.run()
    assert set(statuses(report).values()) == {S.INCOMPLETE}
    assert (report.exit_code, world.source.connectors) == (0, 0)


def test_ac12_ec10_active_unit_finishes_and_no_new_one_starts(world):
    for id in range(1, 6):
        world.source.put("person", id)

    def close(table):
        if table == "person":
            world.clock.at = CLOSED_AT
    world.source.on_read = close
    report = world.run()
    assert [entry for entry in world.output.log if entry[0] == "person"] == [("person", [1, 2])]
    assert world.state.tables["person"].unfinished.after_key == {"id": 2}
    assert statuses(report)["person"] is S.INCOMPLETE
    assert statuses(report)["visit"] is S.INCOMPLETE
    assert report.exit_code == 0
    alert = next(a for a in report.alerts if a.table_name == "visit")
    assert (alert.alert_code, alert.severity) == ("DEPENDENCY_NOT_READY", "MEDIUM")


def test_fr04_ec15_table_waits_for_every_parent(world):
    for table in ("person", "zone"):
        world.source.put(table, 1)
    world.source.put("visit", 10, person=1)
    done = []
    record_audit = world.state.record_audit
    world.state.record_audit = lambda audit: (record_audit(audit), done.append(audit.table))
    assert world.run().exit_code == 0
    assert done.index("visit") > max(done.index("person"), done.index("zone"))


def test_ec04_table_waits_until_patient_tokens_are_ready(world):
    world.tokens.is_ready = False
    report = world.run()
    assert statuses(report)["visit"] is S.NOT_READY
    assert statuses(report)["person"] is S.COMPLETED
    assert "visit" not in world.state.tables
    assert report.exit_code == 1


def test_unavailable_token_service_stops_the_table(world):
    world.tokens.error = RuntimeError(SECRET)
    report = world.run()
    assert report.tables["visit"].code == "TOKEN_LOOKUP_FAILED"
    assert SECRET not in repr(report)


def test_failed_table_blocks_its_dependents_only(world):
    def fail(table):
        if table == "person":
            raise ConnectorError("QUERY_FAILED", "person")
    world.source.on_read = fail
    report = world.run()
    assert statuses(report) == {"zone": S.COMPLETED, "device": S.COMPLETED, "person": S.FAILED,
                                "visit": S.BLOCKED}
    assert report.exit_code == 2


def test_table_that_fails_the_schema_check_is_not_read(world):
    world.source.schema["person"] = TableSchema({}, ("id",))
    reads = []
    world.source.on_read = reads.append
    report = world.run()
    assert "person" not in reads and "visit" not in reads
    assert statuses(report)["person"] is S.FAILED and statuses(report)["visit"] is S.BLOCKED
    assert [a.alert_code for a in report.alerts].count("DEPENDENCY_FAILED") == 1
    assert report.exit_code == 1


def test_unreadable_schema_stops_the_run(world):
    class Broken(fakes.Connector):
        def describe_schema(self):
            raise ConnectorError("CONNECTION_FAILED")
    world.source = lambda source=world.source: Broken(source)
    report = world.run()
    assert report.exit_code == 2
    assert [a.alert_code for a in report.alerts] == ["SOURCE_SCHEMA_READ_FAILED"]


@pytest.mark.parametrize("limit", [1, 2, 3])
def test_ac13_ec11_max_parallel_is_reached_but_not_passed(make_world, limit):
    tables = {f"t{n}": fakes.TABLES["device"] for n in range(6)}
    world = make_world(max_parallel=limit, tables=tables)
    active, peak, lock = set(), [0], threading.Lock()
    together = threading.Barrier(limit)

    def read(table):
        with lock:
            active.add(table)
            peak[0] = max(peak[0], len(active))
        together.wait(timeout=10)       # breaks if fewer than `limit` run together
        with lock:
            active.discard(table)
    world.source.on_read = read
    assert world.run().exit_code == 0
    assert peak[0] == limit
    assert world.source.connectors == 7        # one for each table, and the schema check


def test_ec05_checkpoints_are_independent(world):
    world.source.put("device", 1)
    world.run()
    before = world.checkpoint("person")
    world.source.put("device", 2)

    def fail(table):
        if table == "person":
            raise ConnectorError("QUERY_FAILED", "person")
    world.source.on_read = fail
    world.run()
    assert world.checkpoint("person") == before
    assert world.checkpoint("device") == world.source.version


def test_alert_has_operational_details_and_no_values(world):
    world.source.put("device", 1)
    world.run()
    checkpoint = world.checkpoint("device")
    world.source.oldest["device"] = checkpoint + 1
    report = world.run()
    alert = json.loads(json.dumps(next(a for a in report.alerts
                                       if a.table_name == "device").to_dict()))
    assert alert["alert_code"] == "POSITION_EXPIRED"
    assert (alert["change_version"], alert["retry_count"]) == (checkpoint, 0)
    assert alert["raised_at"] and alert["execution_id"] and alert["recovery_status"]
    assert SECRET not in str(alert)


@pytest.mark.parametrize("codes, expected", [
    ([None], 0),
    (["BATCH_TIMEOUT"], 1),
    (["BATCH_TIMEOUT", "CONNECTION_FAILED"], 2),
    (["CONNECTION_FAILED", "POSITION_EXPIRED"], 4),
    (["POSITION_EXPIRED", "OUTPUT_COMMIT_FAILED", "CONNECTION_FAILED"], 5),
])
def test_most_serious_failure_decides_the_exit_code(codes, expected):
    assert exit_code([TableResult(S.FAILED if code else S.COMPLETED, code)
                      for code in codes]) == expected
