"""F-05 in the engine: rejecting, holding, releasing and recovery. Names give the requirement."""
import copy
import threading
from dataclasses import asdict, replace
from datetime import datetime

import pytest

from agent.core.errors import ConnectorError
from agent.core.interfaces import Reason
from agent.core.pipeline import TableStatus
from tests import fakes
from tests.fakes import EHR, SECRET

COMPLETED, FAILED = TableStatus.COMPLETED, TableStatus.FAILED

TABLES = copy.deepcopy(fakes.TABLES)
TABLES["visit"]["depends_on"] = ["person", "zone", "device"]
TABLES["visit"]["event_time"] = "at"
TABLES["visit"]["columns"].update({
    name: {"nullable": True, "class": "clinical", "action": "keep", **column}
    for name, column in {
        "zone": {"type": "integer", "rules": {"references": "zone"}},
        "device": {"type": "integer", "rules": {"references": "device"}},
        "severity": {"type": "integer", "rules": {"min": 1, "max": 10,
                                                  "reasons": {"range": "SEVERITY_RANGE"}}},
        "at": {"type": "datetime(0)"}}.items()})
TABLES["zone"]["columns"]["size"] = {
    "type": "integer", "nullable": True, "class": "reference", "action": "keep",
    "rules": {"max": 5}}


@pytest.fixture
def world(make_world):
    """Two people, one zone, one device and a visit for each person, already extracted."""
    world = make_world(tables=TABLES)
    world.source.put("zone", 1)
    world.source.put("device", 1)
    for id in (1, 2):
        world.source.put("person", id)
        world.source.put("visit", id * 10, person=id, severity=5)
    assert world.run().exit_code == 0
    assert world.state.quarantined == {} and world.state.history == []
    return world


def record(world, table, id):
    return world.state.quarantined[table, id]


def reason(world, table, id):
    found = world.state.quarantined.get((table, id))
    return found.reason.value if found and found.status != "RESOLVED" else None


def outcomes(world, table, id):
    return [a.outcome for a in world.state.history if (a.table, a.key["id"]) == (table, id)]


# Rejecting one record

def test_ac08_fr07_only_the_bad_row_is_rejected(world):
    for id, severity in ((101, 5), (102, 15), (103, 7)):
        world.source.put("visit", id, person=1, severity=severity)
    report = world.run()
    assert {101, 103} <= set(world.output.current("visit"))
    assert 102 not in world.output.current("visit")
    assert reason(world, "visit", 102) == "SEVERITY_RANGE"
    assert reason(world, "person", 1) is None
    audit = report.tables["visit"].audit
    assert (audit.records, audit.quarantined, audit.quarantined_by_reason) == (
        2, 1, {"SEVERITY_RANGE": 1})
    assert (report.exit_code, report.tables["visit"].status) == (0, COMPLETED)


def test_ac02_value_of_the_wrong_type_is_rejected(world):
    world.source.put("visit", 30, person=1, severity="seven")
    world.run()
    assert reason(world, "visit", 30) == "VALIDATION_FAILED"


def test_ac09_one_reason_in_yaml_order(world):
    world.source.put("visit", 30, person=1, severity=15, zone=99)
    world.run()
    assert outcomes(world, "visit", 30) == ["SEVERITY_RANGE"]


def test_ac12_every_extracted_record_is_accepted_or_quarantined(world):
    for id in range(100, 120):
        world.source.put("visit", id, person=1, severity=id - 100, isDeleted=id % 3 == 0)
    audit = world.run().tables["visit"].audit
    assert audit.records + audit.quarantined == 20
    assert audit.quarantined == 10                     # 0 and 11 to 19
    for id in range(100, 120):
        accepted = id in world.output.current("visit")
        assert accepted != bool(reason(world, "visit", id))


def test_ac13_fr12_corrected_record_is_released_under_its_new_version(world):
    world.source.put("visit", 30, person=1, severity=15)
    world.run()
    world.source.put("visit", 30, severity=6)
    audit = world.run().tables["visit"].audit
    assert world.output.current("visit")[30]["severity"] == 6
    assert record(world, "visit", 30).status == "RESOLVED"
    assert outcomes(world, "visit", 30) == ["SEVERITY_RANGE", "ACCEPTED"]
    assert audit.released == 1


def test_ec09_earlier_accepted_version_stays(world):
    world.source.put("visit", 10, severity=15)
    world.run()
    assert world.output.current("visit")[10]["severity"] == 5


def test_fr09_newer_rejection_moves_the_record_and_keeps_its_start(world):
    world.source.put("visit", 30, person=1, severity=15)
    world.run()
    before = record(world, "visit", 30)
    world.clock.forward(days=1)
    world.source.put("visit", 30, person=99)
    world.tokens.missing = {99}
    world.run()
    after = record(world, "visit", 30)
    assert (after.reason, after.patient_id) == (Reason.TOKEN_MISSING, 99)
    assert after.change_version == world.source.version > before.change_version
    assert after.first_failed_at == before.first_failed_at < after.last_validated_at


@pytest.mark.parametrize("severity", [5, 15])
def test_ac15_fr12_older_version_does_not_touch_a_newer_record(world, severity):
    world.source.put("visit", 30, person=1, severity=50)
    world.run()
    newer = replace(record(world, "visit", 30), change_version=10**6)
    world.state.quarantined["visit", 30] = newer
    world.source.put("visit", 30, severity=severity)
    world.run()
    assert record(world, "visit", 30) == newer


def test_value_failure_is_not_retried_without_a_reason(world):
    world.source.put("visit", 30, person=1, severity=15)
    world.run()
    world.clock.forward(days=1)
    world.run()
    assert outcomes(world, "visit", 30) == ["SEVERITY_RANGE"]


def test_ec16_changed_yaml_checks_quarantined_records_again(world):
    world.source.put("visit", 30, person=1, severity=15)
    world.source.put("visit", 31, person=1, severity=50)
    world.run()
    tables = copy.deepcopy(TABLES)
    tables["visit"]["columns"]["severity"]["rules"]["max"] = 20
    world.config = fakes.make_config(tables=tables, sha256="new")
    version = record(world, "visit", 30).change_version
    world.run()
    assert (30, version) in world.output.committed["visit"]
    assert (reason(world, "visit", 30), reason(world, "visit", 31)) == (None, "SEVERITY_RANGE")
    history = len(world.state.history)
    world.run()
    assert len(world.state.history) == history          # once for each version of the YAML


# Patients

def test_ac04_ac06_ec01_later_duplicate_does_not_affect_the_first(world):
    world.source.put("person", 3, ehr=f"{EHR}0001")
    world.source.put("visit", 30, person=3)
    world.source.put("visit", 11, person=1)
    report = world.run()
    assert reason(world, "person", 3) == "EHR_DUPLICATE"
    assert reason(world, "visit", 30) == "PATIENT_HELD"
    assert 3 not in world.output.current("person")
    assert {1, 2} == set(world.output.current("person"))
    assert 11 in world.output.current("visit")
    assert world.identities.owners[f"{EHR}0001"] == 1
    assert report.exit_code == 0


@pytest.mark.parametrize("ehr, expected", [
    (None, "EHR_MISSING"), ("  ", "EHR_MISSING"), ("EHR1", "EHR_FORMAT"),
    (f"{EHR}0002", "EHR_DUPLICATE"), (f"{EHR}9999", "IDENTITY_CONFLICT")])
def test_ac07_ec03_ec04_ec05_accepted_patient_with_a_bad_ehr_id_is_held(world, ehr, expected):
    owners = dict(world.identities.owners)
    before = world.output.current("person")[1]
    world.source.put("person", 1, ehr=ehr)
    world.source.put("visit", 11, person=1)
    world.source.put("visit", 21, person=2)
    world.run()
    assert reason(world, "person", 1) == expected
    assert reason(world, "visit", 11) == "PATIENT_HELD"
    assert world.output.current("person")[1] == before
    assert {10, 21} <= set(world.output.current("visit"))      # earlier output, other patient
    assert world.identities.owners == owners


def test_ac14_correcting_a_patient_releases_only_valid_rows(world):
    world.source.put("person", 3, ehr=None)
    world.source.put("visit", 30, person=3, severity=5)
    world.source.put("visit", 31, person=3, severity=15)
    world.run()
    assert reason(world, "visit", 31) == "PATIENT_HELD"        # before its own fault (EC-06)
    world.source.put("person", 3, ehr=f"{EHR}0003")
    world.output.log.clear()
    world.run()
    assert reason(world, "person", 3) is None and reason(world, "visit", 30) is None
    assert reason(world, "visit", 31) == "SEVERITY_RANGE"
    assert outcomes(world, "visit", 31) == ["PATIENT_HELD", "SEVERITY_RANGE"]
    tables = [table for table, _ in world.output.log]
    assert tables.index("person") < tables.index("visit")


def test_held_record_waits_without_a_limit(world):
    world.source.put("person", 3, ehr=None)
    world.source.put("visit", 30, person=3)
    for _ in range(6):
        world.clock.forward(days=1)
        assert world.run().exit_code == 0
    assert record(world, "visit", 30).status == "OPEN"
    assert record(world, "visit", 30).retry_count == 0
    assert outcomes(world, "visit", 30) == ["PATIENT_HELD"]    # not read again while held


def test_token_retries_start_again_after_another_reason(world):
    world.tokens.missing = {3}
    world.source.put("visit", 30, person=3)
    world.run()
    world.clock.forward(minutes=30)
    world.run()
    assert record(world, "visit", 30).retry_count == 1
    world.source.put("person", 3, ehr=None)
    world.source.put("visit", 30)
    world.run()
    assert (reason(world, "visit", 30), record(world, "visit", 30).retry_count) == (
        "PATIENT_HELD", 0)


def test_released_patient_without_a_token_then_waits_for_the_token(world):
    world.tokens.missing = {3}
    world.source.put("person", 3, ehr=None)
    world.source.put("visit", 30, person=3)
    world.run()
    assert reason(world, "visit", 30) == "PATIENT_HELD"
    world.source.put("person", 3, ehr=f"{EHR}0003")
    world.run()
    assert reason(world, "visit", 30) == "TOKEN_MISSING"
    assert record(world, "visit", 30).retry_count == 0
    world.tokens.missing = set()
    world.clock.forward(minutes=30)
    world.run()
    assert 30 in world.output.current("visit")


def test_ec07_row_moved_to_a_valid_patient_is_accepted(world):
    world.source.put("person", 3, ehr=None)
    world.source.put("visit", 30, person=3)
    world.run()
    world.source.put("visit", 30, person=1)
    world.run()
    assert 30 in world.output.current("visit") and reason(world, "visit", 30) is None


def test_ec13_deleting_a_held_patient_keeps_the_hold(world):
    world.source.put("person", 1, ehr=None)
    world.run()
    world.source.delete("person", 1)
    world.source.put("visit", 11, person=1)
    world.run()
    assert 1 not in world.output.current("person")
    assert reason(world, "person", 1) == "EHR_MISSING"
    assert reason(world, "visit", 11) == "PATIENT_HELD"
    assert outcomes(world, "person", 1) == ["EHR_MISSING", "DELETED"]
    world.config = replace(world.config, classification_sha256="new")
    world.run()                                         # a retry finds no row
    assert reason(world, "person", 1) == "EHR_MISSING"


def test_ehr_id_of_a_deleted_patient_is_not_free(world):
    world.source.delete("person", 1)
    world.run()
    world.source.put("person", 3, ehr=f"{EHR}0001")
    world.run()
    assert reason(world, "person", 3) == "EHR_DUPLICATE"


def test_patient_rejected_for_another_reason_takes_no_ehr_id(world):
    world.source.put("person", 3, note=5)
    world.run()
    assert reason(world, "person", 3) == "VALIDATION_FAILED"
    assert 3 not in world.identities.owners.values()


def test_ec02_registration_decides_between_concurrent_duplicates(world):
    # Another worker registers the EHR-ID after this one has looked it up.
    look_up = world.identities.check

    def check(ehr_ids):
        found = look_up(ehr_ids)
        world.identities.owners[f"{EHR}0003"] = 99
        return found
    world.identities.check = check
    world.source.put("person", 3)
    world.run()
    assert reason(world, "person", 3) == "EHR_DUPLICATE"
    assert 3 not in world.output.current("person")


def test_ec02_duplicates_in_one_page(world):
    for id in (3, 4):
        world.source.put("person", id, ehr=f"{EHR}5555")
    world.run()
    assert (reason(world, "person", 3), reason(world, "person", 4)) == (None, "EHR_DUPLICATE")


def test_registry_stand_in_is_atomic():
    registry, results = fakes.Identities(), []
    start = threading.Barrier(8)

    def register(patient):
        start.wait(timeout=10)
        results.append(registry.register({patient: "same"}))
    threads = [threading.Thread(target=register, args=(n,)) for n in range(8)]
    [t.start() for t in threads], [t.join() for t in threads]
    assert sum(not r for r in results) == 1


# References

def test_missing_reference_is_retried_until_it_exists(world):
    world.source.put("visit", 30, person=1, device=2)
    world.source.put("visit", 31, person=1, zone=2)
    world.source.put("visit", 32, person=1, device=1, zone=1)
    world.run()
    assert reason(world, "visit", 30) == reason(world, "visit", 31) == "REFERENCE_NOT_FOUND"
    assert 32 in world.output.current("visit")
    world.source.put("device", 2)
    world.source.put("zone", 2)
    world.run()
    assert {30, 31} <= set(world.output.current("visit"))


def test_reference_to_a_deleted_parent(world):
    world.source.put("device", 1, isDeleted=True)
    world.source.put("device", 2)
    world.source.put("visit", 30, person=1, device=1)
    world.run()
    assert 30 in world.output.current("visit")          # a logically deleted record exists
    world.source.delete("device", 2)
    world.source.put("visit", 31, person=1, device=2)
    world.run()
    assert reason(world, "visit", 31) == "REFERENCE_NOT_FOUND"


def test_keys_that_were_never_recorded_stop_the_dependent_table(world):
    del world.state.keys["device"]
    world.source.put("device", 2)
    world.source.put("visit", 30, person=1, device=2)
    before = world.checkpoint("visit")
    report = world.run()
    assert report.tables["device"].status is COMPLETED
    assert report.tables["visit"].code == "STATE_FAILED"
    assert world.checkpoint("visit") == before
    assert "device" not in world.state.keys             # a partial set would reject good rows


# Full tables

def test_fr08_ec18_bad_row_of_a_full_table(world):
    world.source.put("zone", 2, size=9)
    world.source.put("zone", 3, size=5)
    world.source.put("visit", 30, person=1, zone=2)
    first = world.run()
    assert set(world.output.current("zone")) == {1, 3}
    assert (reason(world, "zone", 2), reason(world, "visit", 30)) == (
        "VALIDATION_FAILED", "REFERENCE_NOT_FOUND")
    assert first.tables["zone"].status is COMPLETED
    second = world.run()
    assert "zone" in [a.table_name for a in first.alerts]
    assert "zone" not in [a.table_name for a in second.alerts]      # not news any more
    assert outcomes(world, "zone", 2) == ["VALIDATION_FAILED"] * 2
    world.source.put("zone", 2, size=1)
    world.run()
    assert set(world.output.current("zone")) == {1, 2, 3}
    assert 30 in world.output.current("visit")
    assert record(world, "zone", 2).status == "RESOLVED"


def test_fr08_row_gone_from_a_full_table_closes_its_record(world):
    world.source.put("zone", 2, size=9)
    world.run()
    world.source.delete("zone", 2)
    world.run()
    assert record(world, "zone", 2).status == "RESOLVED"
    assert outcomes(world, "zone", 2) == ["VALIDATION_FAILED", "DELETED"]


def test_fr08_quarantine_failure_is_not_reported_as_an_unpublished_table(world):
    world.source.put("zone", 2, size=9)
    world.source.put("zone", 3)
    world.state.at["quarantine"] = RuntimeError(SECRET)
    report = world.run()
    assert (report.tables["zone"].code, report.exit_code) == ("STATE_FAILED", 5)
    assert 3 in world.output.current("zone")
    world.run()
    assert reason(world, "zone", 2) == "VALIDATION_FAILED"


# Logical deletion

def test_ac16_valid_logical_delete_is_accepted(world):
    world.source.put("visit", 10, isDeleted=True)
    world.run()
    assert world.output.current("visit")[10]["isDeleted"] is True
    assert reason(world, "visit", 10) is None


def test_ac16_fr10_rejected_logical_delete_is_no_longer_active(world):
    world.source.put("visit", 10, isDeleted=True, severity=15)
    audit = world.run().tables["visit"].audit
    committed = world.output.committed["visit"][10, world.source.version]
    assert (committed.row, committed.is_deleted, committed.is_deletion_record) == (
        None, True, True)
    assert committed.source_operation != "DELETE"
    assert 10 not in world.output.current("visit")
    assert reason(world, "visit", 10) == "SEVERITY_RANGE"
    assert (audit.records, audit.quarantined, audit.deletion_records, audit.logical_deletes) == (
        0, 1, 1, 0)


def test_ec10_ac15_release_replaces_the_deletion_record(world):
    world.source.put("visit", 30, person=99)
    world.tokens.missing = {99}
    world.run()
    world.source.put("visit", 30, isDeleted=True)
    world.run()
    version = record(world, "visit", 30).change_version
    assert version == world.source.version
    world.tokens.missing = set()
    world.clock.forward(minutes=30)
    world.run()
    assert world.output.committed["visit"][30, version].row["isDeleted"] is True
    assert world.output.current("visit")[30]["isDeleted"] is True


def test_fr10_unusable_flag_gives_no_deletion_record(world):
    world.source.put("visit", 10, isDeleted="yes")
    audit = world.run().tables["visit"].audit
    assert audit.deletion_records == 0
    assert record(world, "visit", 10).is_deleted is None
    assert 10 in world.output.current("visit")


def test_ec12_deleting_a_quarantined_row_closes_its_record(world):
    world.source.put("visit", 10, severity=15)
    world.run()
    world.source.delete("visit", 10)
    world.run()
    assert 10 not in world.output.current("visit")
    assert record(world, "visit", 10).status == "RESOLVED"
    assert outcomes(world, "visit", 10) == ["SEVERITY_RANGE", "DELETED"]


# Failure and recovery

@pytest.mark.parametrize("part, point, code, exit_code", [
    ("identities", "check", "IDENTITY_CHECK_FAILED", 1),
    ("identities", "register", "IDENTITY_CHECK_FAILED", 1),
    ("output", "commit", "OUTPUT_COMMIT_FAILED", 5),
    ("output", "after commit", "OUTPUT_COMMIT_FAILED", 5),
    ("state", "quarantine", "STATE_FAILED", 5),
    ("state", "save", "STATE_FAILED", 5),
])
def test_ac18_ec14_ec19_failure_accepts_nothing_and_is_replayed(world, part, point, code,
                                                                exit_code):
    world.source.put("person", 3)
    world.source.put("person", 4, ehr=f"{EHR}0001")
    before = world.checkpoint("person")
    target = getattr(world, part)
    world.source.on_read = lambda table: (
        table == "person" and target.at.setdefault(point, RuntimeError(SECRET)))
    report = world.run()
    assert (report.tables["person"].status, report.tables["person"].code) == (FAILED, code)
    assert report.exit_code == exit_code
    assert world.checkpoint("person") == before
    assert report.tables["visit"].status is TableStatus.BLOCKED
    assert SECRET not in repr(report)
    if part == "identities":
        assert 3 not in world.output.current("person")
    world.source.on_read = lambda table: None
    target.at.clear()
    assert world.run().exit_code == 0
    assert set(world.output.current("person")) == {1, 2, 3}
    assert reason(world, "person", 4) == "EHR_DUPLICATE"


@pytest.mark.parametrize("point, table", [("held", "visit"), ("accepted keys", "device")])
def test_ac18_state_failure_stops_the_table(world, point, table):
    world.source.put(table, 30, **({"person": 1} if table == "visit" else {}))
    before = world.checkpoint(table)
    world.source.on_read = lambda name: (
        name == table and world.state.at.setdefault(point, RuntimeError(SECRET)))
    assert world.run().tables[table].code == "STATE_FAILED"
    assert world.checkpoint(table) == before
    world.source.on_read = lambda name: None
    world.state.at.clear()
    world.run()
    assert 30 in world.output.current(table)


def test_ac18_broken_rules_engine_accepts_nothing(world, monkeypatch):
    def fail(*_):
        raise RuntimeError(SECRET)
    monkeypatch.setattr("agent.core.pipeline.broken_rules", fail)
    world.source.put("device", 2)
    before = world.checkpoint("device")
    zones = dict(world.output.committed["zone"])
    report = world.run()
    assert report.tables["device"].code == "VALIDATION_ENGINE_ERROR"
    assert report.tables["zone"].code == "FULL_EXTRACTION_FAILED"
    assert report.tables["zone"].cause == "VALIDATION_ENGINE_ERROR"
    assert report.exit_code == 1
    assert world.checkpoint("device") == before and 2 not in world.output.current("device")
    assert world.output.committed["zone"] == zones
    assert world.state.quarantined == {} and SECRET not in repr(report)


def test_ac14_repeated_release_has_no_second_effect(world):
    world.source.put("visit", 30, person=1, device=2)
    world.run()
    world.source.put("device", 2)
    version = record(world, "visit", 30).change_version
    world.source.on_read = lambda table: (
        table == "visit" and world.state.at.setdefault("quarantine", RuntimeError(SECRET)))
    assert world.run().tables["visit"].code == "STATE_FAILED"      # committed, but not closed
    world.source.on_read = lambda table: None
    world.state.at.clear()
    world.run()
    assert [k for k in world.output.committed["visit"] if k[0] == 30] == [(30, version)]
    assert reason(world, "visit", 30) is None


def test_retry_that_cannot_read_the_source_keeps_the_record(world):
    world.source.put("visit", 30, person=1, device=2)
    world.run()
    world.source.put("device", 2)

    def fail(table):
        if table == "visit":
            raise ConnectorError("QUERY_FAILED", "visit")
    world.source.on_read = fail
    world.run()
    assert reason(world, "visit", 30) == "REFERENCE_NOT_FOUND"


def test_fr11_release_follows_event_time(make_world):
    world = make_world(tables=TABLES, batch_rows=10)
    world.source.put("person", 1)
    for id, day in ((30, 3), (31, 1), (32, None), (33, 1)):
        world.source.put("visit", id, person=1, device=2,
                         at=day and datetime(2029, 1, day))
    world.run()
    world.source.put("device", 2)
    world.output.log.clear()
    world.run()
    assert ("visit", [31, 33, 30, 32]) in world.output.log


# Review and reporting

def test_ac17_old_record_is_flagged_once_and_kept(world):
    world.source.put("visit", 30, person=1, severity=15)
    world.source.put("zone", 2, size=9)
    world.run()

    def reviews():
        return [(a.table_name, a.severity, a.counts) for a in world.run().alerts
                if a.alert_code == "RETENTION_REVIEW_REQUIRED"]
    world.clock.forward(days=89)
    assert reviews() == []
    world.clock.forward(days=1)
    assert sorted(reviews()) == [("visit", "MEDIUM", {"records": 1}),
                                 ("zone", "MEDIUM", {"records": 1})]
    world.clock.forward(days=400)
    assert reviews() == []
    for table, id in (("visit", 30), ("zone", 2)):
        assert record(world, table, id).review_due and record(world, table, id).status == "OPEN"


def test_new_rejections_raise_one_alert_with_counts(world):
    world.source.put("visit", 30, person=1, severity=15)
    world.source.put("visit", 31, person=1, severity=0)
    world.source.put("visit", 32, person=1, device=9)
    report = world.run()
    alert, = [a for a in report.alerts if a.alert_code == "RECORDS_QUARANTINED"]
    assert (alert.table_name, alert.severity) == ("visit", "MEDIUM")
    assert alert.to_dict()["counts"] == {"SEVERITY_RANGE": 2, "REFERENCE_NOT_FOUND": 1}
    assert world.run().alerts == ()


def test_ac19_ac20_records_are_traceable_and_hold_no_values(world):
    world.source.put("person", 3, ehr="EHR-WRONG")
    world.source.put("person", 7654, ehr=f"{EHR}0001")
    world.source.put("visit", 30, person=3)
    report = world.run()
    saved = record(world, "visit", 30)
    assert (saved.source_id, saved.config_version, saved.config_sha256, saved.patient_id) == (
        "s", "3", "hash", 3)
    assert saved.last_execution_id == report.run.execution_id
    stored = repr([asdict(r) for r in world.state.quarantined.values()]
                  + [asdict(a) for a in world.state.history])
    assert not any(value in stored for value in (SECRET, EHR, "EHR-WRONG"))
    shown = repr((report, world.state.quarantined.values(), world.state.history,
                  [a.to_dict() for a in report.alerts]))
    assert not any(value in shown for value in (SECRET, EHR, "EHR-WRONG", "7654"))
