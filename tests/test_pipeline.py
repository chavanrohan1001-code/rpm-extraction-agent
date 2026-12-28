"""F-04, one table at a time. Test names give the requirement they prove."""
from dataclasses import asdict, replace

import pytest

from agent.core.errors import ConnectorError, ExtractionError
from agent.core.interfaces import Pass, TableState
from agent.core.pipeline import TableStatus
from tests import fakes
from tests.fakes import CLOSED_AT, EHR, SECRET

COMPLETED, FAILED = TableStatus.COMPLETED, TableStatus.FAILED


@pytest.fixture
def loaded(world):
    """Five devices, two people and two visits, already extracted once."""
    for id in range(1, 6):
        world.source.put("device", id)
    for id in (1, 2):
        world.source.put("person", id)
        world.source.put("visit", id * 10, person=id)
        world.source.put("zone", id)
    assert world.run().exit_code == 0
    world.output.log.clear()
    return world


def device(report):
    return report.tables["device"]


# Initial load

def test_ac02_ec01_changes_during_the_initial_load_are_not_lost(world):
    for id in range(1, 7):
        world.source.put("device", id)
    start = world.source.version
    reads = []

    def change(table):
        if table == "device":
            reads.append(table)
            if len(reads) == 2:        # ids 1 and 2 have been read
                world.source.on_read = lambda table: None
                world.source.put("device", 1, note="changed")
                world.source.put("device", 0)
                world.source.delete("device", 2)
                world.source.delete("device", 6)
    world.source.on_read = change
    report = world.run()
    assert device(report).status is COMPLETED
    assert device(report).audit.starting_version == start
    assert world.matches("device")


def test_fr03_start_is_saved_before_reading_and_becomes_the_checkpoint(world):
    for id in range(1, 6):
        world.source.put("device", id)
    start = world.source.version
    seen = []
    world.source.on_read = lambda table: (
        table == "device" and seen.append(world.state.tables.get("device")))
    states = []
    save = world.state.save
    world.state.save = lambda table, old, new: (save(table, old, new), states.append(
        (table, new.checkpoint)))
    world.run()
    assert seen[0] == TableState(None, Pass("initial", {"v": start}, {"v": start}))
    assert next(c for t, c in states if t == "device" and c) == {"v": start}


def test_fr03_initial_load_resumes_where_it_stopped(world):
    for id in range(1, 6):
        world.source.put("device", id)
    start = world.source.version

    def close(table):
        if table == "device":
            world.clock.at = CLOSED_AT
    world.source.on_read = close
    assert device(world.run()).status is TableStatus.INCOMPLETE
    assert world.state.tables["device"] == TableState(
        None, Pass("initial", {"v": start}, {"v": start}, {"id": 2}))
    world.source.on_read = lambda table: None
    world.source.put("device", 1, note="later")
    world.clock.at = CLOSED_AT.replace(hour=18)
    world.output.log.clear()
    assert device(world.run()).status is COMPLETED
    assert world.output.log[0] == ("device", [3, 4])
    assert world.matches("device")


def test_ec16_row_deleted_logically_before_the_first_load_keeps_its_flag(world):
    world.source.put("device", 1, isDeleted=True)
    report = world.run()
    assert world.output.current("device")[1]["isDeleted"] is True
    assert device(report).audit.logical_deletes == 1


# Changes

def test_ac03_ec02_ec03_net_changes_are_captured(loaded):
    source = loaded.source
    source.put("device", 1, note="a")
    source.put("device", 1, note="b")
    source.put("device", 7)
    source.put("device", 8)
    source.delete("device", 8)
    report = loaded.run()
    assert loaded.matches("device")
    audit = device(report).audit
    assert (audit.records, audit.physical_deletes) == (3, 1)
    assert loaded.checkpoint("device") == source.version


def test_ac04_ec07_logical_delete_is_an_update_with_the_flag(loaded):
    loaded.source.put("person", 1, isDeleted=True)
    loaded.state.tables["person"] = TableState({"v": loaded.source.version - 1})
    loaded.source.changed["person"][1] = (loaded.source.version, "U")
    audit = loaded.run().tables["person"].audit
    record = loaded.output.committed["person"][1, loaded.source.version]
    assert (record.source_operation, record.is_deleted) == ("UPDATE", True)
    assert record.row["isDeleted"] is True
    assert (audit.updates, audit.logical_deletes, audit.physical_deletes) == (1, 1, 0)


def test_ac05_ec19_physical_delete_keeps_key_and_operation(loaded):
    loaded.source.delete("device", 3)
    report = loaded.run()
    record = loaded.output.committed["device"][3, loaded.source.version]
    assert (record.source_operation, record.row, record.is_deleted) == ("DELETE", None, None)
    assert record.record_key == {"id": 3}
    assert device(report).audit.physical_deletes == 1
    assert report.exit_code == 0


def test_ac10_ec09_changes_after_the_target_are_left_for_the_next_pass(loaded):
    source = loaded.source
    for id in (1, 2, 3):
        source.put("device", id, note="first")
    target = source.version
    reads = []

    def change(table):
        reads.append(table)
        if reads.count("device") == 2:         # the first page is committed
            source.on_read = lambda table: None
            source.put("device", 1, note="second")
    source.on_read = change
    loaded.run()
    assert loaded.checkpoint("device") == target
    assert not loaded.matches("device")
    loaded.run()
    assert loaded.matches("device")


def test_ac11_pages_have_no_gaps_or_repeats(loaded):
    for id in range(1, 6):
        loaded.source.put("device", id, note="new")
    loaded.run()
    assert [ids for table, ids in loaded.output.log if table == "device"] == [[1, 2], [3, 4], [5]]


@pytest.mark.parametrize("bad", ["repeated", "stuck", "oversized"])
def test_fr09_bad_pages_are_refused(loaded, monkeypatch, bad):
    original = fakes.Snapshot.changes

    def changes(self, table, position, after_key, limit):
        if bad == "stuck":
            return original(self, table, position, None, limit)
        page = original(self, table, position, after_key, 100)
        return [page[0], page[0]] if bad == "repeated" else page
    monkeypatch.setattr(fakes.Snapshot, "changes", changes)
    for id in range(1, 6):
        loaded.source.put("device", id)
    before = loaded.checkpoint("device")
    assert device(loaded.run()).code == "PAGINATION_FAILED"
    assert loaded.checkpoint("device") == before


# Failure and recovery

@pytest.mark.parametrize("part, point, code", [
    ("output", "stage", "OUTPUT_COMMIT_FAILED"),
    ("output", "validate", "OUTPUT_COMMIT_FAILED"),
    ("output", "commit", "OUTPUT_COMMIT_FAILED"),
    ("output", "after commit", "OUTPUT_COMMIT_FAILED"),
    ("state", "save", "STATE_FAILED"),
    ("state", "load", "STATE_FAILED"),
    ("state", "lease", "STATE_FAILED"),
])
def test_ac07_ac08_ec06_failure_at_any_step_is_replayed_safely(loaded, part, point, code):
    before = loaded.checkpoint("device")
    for id in (1, 2, 3):
        loaded.source.put("device", id, note="new")
    target = getattr(loaded, part)
    original = loaded.source.on_read
    if point in ("load", "lease"):
        name = "load" if point == "load" else "lease"
        real = getattr(target, name)

        def fail(table, *rest):
            if table == "device":
                raise RuntimeError(SECRET)
            return real(table, *rest)
        setattr(target, name, fail)
    else:
        loaded.source.on_read = lambda table: (
            table == "device" and target.at.setdefault(point, RuntimeError(SECRET)))
    report = loaded.run()
    assert (device(report).status, device(report).code) == (FAILED, code)
    assert report.exit_code == 5
    assert loaded.checkpoint("device") == before
    assert loaded.output.staged == {}
    assert SECRET not in repr(report)
    loaded.source.on_read = original
    target.at.clear()
    if point in ("load", "lease"):
        setattr(target, name, real)
    assert device(loaded.run()).status is COMPLETED
    assert loaded.matches("device")


def test_ac14_ec20_competing_checkpoint_is_not_overwritten(loaded):
    loaded.source.put("device", 1)
    other = TableState({"v": loaded.source.version + 50})

    def compete(table):
        if table == "device":
            loaded.state.tables["device"] = other
    loaded.source.on_read = compete
    report = loaded.run()
    assert device(report).code == "CHECKPOINT_CONFLICT"
    assert report.exit_code == 5
    assert loaded.state.tables["device"] == other


def test_ac14_ec14_table_held_by_another_worker_is_not_read(loaded):
    loaded.state.held["device"] = "another worker"
    reads = []
    loaded.source.on_read = reads.append
    assert device(loaded.run()).code == "CHECKPOINT_CONFLICT"
    assert "device" not in reads
    assert loaded.state.held == {"device": "another worker"}


@pytest.mark.parametrize("code", ["DEADLOCK_DETECTED", "SNAPSHOT_CONFLICT", "CONNECTION_FAILED"])
def test_ec18_whole_unit_is_repeated(loaded, code):
    loaded.source.put("device", 1, note="new")
    failures = [ConnectorError(code, "device", retryable=True) for _ in range(2)]

    def fail(table):
        if table == "device" and failures:
            raise failures.pop()
    loaded.source.on_read = fail
    result = device(loaded.run())
    assert (result.status, result.retries) == (COMPLETED, 2)
    assert loaded.clock.slept == [2.0, 4.0]
    assert loaded.matches("device")


def test_unit_gives_up_after_three_attempts(loaded):
    def fail(table):
        if table == "device":
            raise ConnectorError("DEADLOCK_DETECTED", "device", retryable=True)
    loaded.source.on_read = fail
    report = loaded.run()
    assert device(report).code == "DEADLOCK_DETECTED"
    assert loaded.clock.slept == [2.0, 4.0]
    assert report.exit_code == 2


def test_fr11_timed_out_unit_is_discarded_and_not_repeated_now(loaded):
    before = loaded.checkpoint("device")

    def fail(table):
        if table == "device":
            raise ConnectorError("BATCH_TIMEOUT", "device")
    loaded.source.on_read = fail
    report = loaded.run()
    assert device(report).code == "BATCH_TIMEOUT"
    assert (loaded.checkpoint("device"), loaded.clock.slept, report.exit_code) == (before, [], 1)


def test_ac09_ec13_expired_checkpoint_stops_the_table_and_is_kept(loaded):
    before = loaded.checkpoint("device")
    loaded.source.put("device", 1)
    loaded.source.oldest["device"] = before + 1
    report = loaded.run()
    assert device(report).code == "POSITION_EXPIRED"
    assert report.exit_code == 4
    assert loaded.checkpoint("device") == before
    assert report.tables["person"].status is COMPLETED
    assert not any(table == "device" for table, _ in loaded.output.log)     # no reload


def test_schema_change_before_the_commit_discards_the_unit(loaded):
    loaded.source.put("device", 1, note="new")

    def change(table):
        if table == "device":
            schema = loaded.source.schema["device"]
            loaded.source.schema["device"] = replace(schema, key=("other",))
    loaded.source.on_read = change
    before = loaded.checkpoint("device")
    assert device(loaded.run()).code == "SCHEMA_CHANGED_DURING_RUN"
    assert loaded.checkpoint("device") == before
    assert loaded.output.staged == {} and loaded.output.log == []


# Full tables

def test_ac01_full_table_is_published_whole(loaded):
    loaded.source.delete("zone", 1)
    for id in (3, 4, 5):
        loaded.source.put("zone", id)
    assert loaded.run().tables["zone"].audit.records == 4
    assert {id for id, _ in loaded.output.committed["zone"]} == {2, 3, 4, 5}
    assert "zone" not in loaded.state.tables


def test_fr08_full_table_is_read_from_one_snapshot(loaded):
    for id in (3, 4, 5):
        loaded.source.put("zone", id)
    loaded.source.on_read = lambda table: loaded.source.put("zone", 99, note="later")
    loaded.run()
    assert 99 not in {id for id, _ in loaded.output.committed["zone"]}


@pytest.mark.parametrize("cause, exit_code", [
    (ConnectorError("QUERY_FAILED", "zone"), 2), (RuntimeError(SECRET), 1)])
def test_ac16_ec17_failed_full_extraction_keeps_the_previous_output(loaded, cause, exit_code):
    previous = dict(loaded.output.committed["zone"])
    for id in (3, 4, 5):
        loaded.source.put("zone", id)
    reads = []

    def fail(table):
        reads.append(table)
        if reads.count("zone") == 2:
            raise cause
    loaded.source.on_read = fail
    report = loaded.run()
    assert report.tables["zone"].code == "FULL_EXTRACTION_FAILED"
    assert report.exit_code == exit_code
    assert loaded.output.committed["zone"] == previous
    assert loaded.output.staged == {}
    assert report.tables["visit"].code == "DEPENDENCY_FAILED"
    assert SECRET not in repr(report)


# Quarantine

@pytest.fixture
def held(loaded):
    """Visit 30 belongs to a patient without a token."""
    loaded.tokens.missing = {3}
    loaded.source.put("visit", 25, person=1)
    loaded.source.put("visit", 30, person=3, isDeleted=True)
    loaded.first = loaded.run()
    return loaded


def quarantined(world):
    return world.state.quarantined["visit", 30]


def test_ac06_ec12_record_without_a_token_is_held_and_the_rest_continue(held):
    assert 25 in held.output.current("visit") and 30 not in held.output.current("visit")
    result = held.first.tables["visit"]
    assert (result.status, result.audit.quarantined, held.first.exit_code) == (COMPLETED, 1, 0)
    assert held.checkpoint("visit") == held.source.version
    record = quarantined(held)
    assert (record.change_version, record.source_operation, record.is_deleted, record.status
            ) == (held.source.version, "INSERT", True, "OPEN")


def test_fr13_quarantine_holds_no_ehr_id_or_row_values(held):
    stored = repr(asdict(quarantined(held)))
    assert SECRET not in stored and EHR not in stored
    assert "30" not in repr(quarantined(held)).split("change_version")[0]


def test_ac15_record_is_retried_with_its_original_metadata(held):
    original = quarantined(held)
    held.tokens.missing = set()
    held.source.rows["visit"][30]["note"] = "current"
    held.clock.forward(minutes=30)
    result = held.run().tables["visit"]
    record = held.output.committed["visit"][30, original.change_version]
    assert (record.source_operation, record.row["note"], record.is_deleted) == (
        "INSERT", "current", True)
    assert (quarantined(held).status, result.token_retries) == ("RESOLVED", 1)
    assert quarantined(held).first_failed_at == original.first_failed_at


def test_fr13_record_is_not_retried_too_early_or_twice_in_a_run(held):
    held.clock.forward(minutes=29)
    assert held.run().tables["visit"].token_retries == 0
    held.clock.forward(minutes=1)
    assert held.run().tables["visit"].token_retries == 1
    assert quarantined(held).retry_count == 1


def test_fr13_record_is_not_retried_in_the_run_that_held_it(make_world):
    # Patients have not been synchronised again, so nothing can have changed.
    world = make_world(retry_after_minutes=0)
    world.tokens.missing = {3}
    world.source.put("visit", 30, person=3)
    assert world.run().tables["visit"].token_retries == 0
    assert world.run().tables["visit"].token_retries == 1


def test_fr13_retry_limit_is_reported_once_and_the_record_is_kept(held):
    held.clock.forward(minutes=30)
    held.run()
    held.clock.forward(minutes=30)
    report = held.run()
    assert report.tables["visit"].code == "QUARANTINE_LIMIT_EXCEEDED"
    assert report.exit_code == 1
    assert quarantined(held).status == "LIMIT_EXCEEDED"
    held.clock.forward(minutes=30)
    assert held.run().exit_code == 0
    assert quarantined(held).status == "LIMIT_EXCEEDED"


def test_fr13_row_deleted_while_held_becomes_a_delete(held):
    held.source.delete("visit", 30)
    held.source.changed["visit"].pop(30)       # only the retry can find out
    held.clock.forward(minutes=30)
    version = quarantined(held).change_version
    held.run()
    assert held.output.committed["visit"][30, version].source_operation == "DELETE"
    assert quarantined(held).status == "RESOLVED"


def test_fr13_later_change_closes_or_keeps_the_record(held):
    original = quarantined(held)
    held.source.put("visit", 30, note="again")
    held.run()
    assert quarantined(held).change_version == held.source.version > original.change_version
    assert quarantined(held).first_failed_at == original.first_failed_at
    held.source.put("visit", 30, person=1)
    held.run()
    assert quarantined(held).status == "RESOLVED"
    assert held.matches("visit")


def test_fr13_quarantine_is_saved_before_the_checkpoint(loaded):
    loaded.tokens.missing = {3}
    loaded.source.put("visit", 30, person=3)
    before = loaded.checkpoint("visit")
    loaded.state.at["quarantine"] = RuntimeError(SECRET)
    assert loaded.run().tables["visit"].code == "STATE_FAILED"
    assert loaded.checkpoint("visit") == before
    loaded.run()
    assert quarantined(loaded).status == "OPEN"


def test_deletes_and_empty_references_are_not_quarantined(loaded):
    loaded.tokens.missing = {1, 2}
    loaded.source.delete("visit", 10)
    loaded.source.put("visit", 40, person=None)
    loaded.run()
    assert loaded.state.quarantined == {}
    assert 40 in loaded.output.current("visit")


def test_token_service_failure_stops_the_table(loaded):
    loaded.source.put("visit", 30, person=1)
    before = loaded.checkpoint("visit")

    def fail(ids):
        raise RuntimeError(SECRET)
    loaded.tokens.existing = fail
    report = loaded.run()
    assert report.tables["visit"].code == "TOKEN_LOOKUP_FAILED"
    assert loaded.checkpoint("visit") == before


# Records

def test_ac17_audit_and_metadata(loaded):
    start = loaded.checkpoint("device")
    loaded.source.put("device", 1)
    report = loaded.run()
    audit = next(a for a in reversed(loaded.state.audits) if a.table == "device")
    assert audit == device(report).audit
    assert (audit.starting_version, audit.ending_version) == (start, loaded.source.version)
    assert (audit.mode, audit.status, audit.checkpoint_moved, audit.config_version) == (
        "change_tracking", "COMPLETED", True, "3")
    record = loaded.output.committed["device"][1, loaded.source.version]
    assert (record.table_name, record.execution_id) == ("device", report.run.execution_id)


def test_nfr04_values_do_not_reach_reports_or_reprs(held):
    text = repr((held.first, held.state.audits, held.output.committed["visit"].values()))
    assert SECRET not in text and EHR not in text


def test_errors_say_codes_only():
    assert str(ExtractionError("A", "t", cause="B")) == "A table=t cause=B"
