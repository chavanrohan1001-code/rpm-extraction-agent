"""F-06: the token step with the real TokenIssuer, alone and in whole runs."""
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from agent.core.errors import ExtractionError
from agent.core.interfaces import Reason, TokenStatus
from agent.core.pipeline import TableStatus as S
from agent.core.tokens import TokenIssuer
from agent.protect.identity_keys import HmacIdentityKeys
from tests import fakes
from tests.conftest import World
from tests.fakes import EHR, SECRET

OLD, NEW = b"a" * 32, b"b" * 32
LOST = ExtractionError("TOKEN_REQUEST_TIMEOUT", retryable=True)
DOWN = ExtractionError("TOKEN_SERVICE_UNAVAILABLE", retryable=True)
UNDER = TokenStatus.UNDER_INVESTIGATION


class TokenWorld(World):
    def __init__(self, parallel=1, **settings):
        super().__init__(**settings)
        tokenisation = self.config.source.tokenisation.model_copy(
            update={"max_parallel_requests": parallel})
        source = self.config.source.model_copy(update={"tokenisation": tokenisation})
        self.config = replace(self.config, source=source)
        self.service, self.registry = fakes.Service(), fakes.Registry()
        self.tokens = self.issuer()

    def issuer(self, secrets=None, uniform=lambda low, high: 1.0, **source):
        return TokenIssuer(self.config.source.model_copy(update=source), self.service,
                           self.registry, HmacIdentityKeys(secrets or {"1": OLD}),
                           self.clock.now, self.clock.slept.append, uniform)

    def patients(self, *ids):
        for id in ids:
            self.source.put("person", id)
            self.source.put("visit", id * 10, person=id)

    def statuses(self):
        return sorted(a.status for a in self.registry.assignments.values())

    def assignment(self, patient):
        return self.registry.links("s", {patient})[patient]


@pytest.fixture
def world():
    return TokenWorld()


def ehrs(*ids):
    return {id: f"{EHR}{id:04d}" for id in ids}


def code_of(call, *args):
    with pytest.raises(ExtractionError) as caught:
        call(*args)
    assert not caught.value.retryable              # or F-04 would repeat the unit
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    return caught.value.code


def secrets_of(world):
    """Everything that must not be in a log, alert or error."""
    hashes = [value for a in world.registry.assignments.values()
              for value in (a.lookup_key, a.token) if value]
    return [EHR, SECRET, *hashes, *(r.idempotency_key for r in world.service.requests)]


# One unit

def test_ac01_request_names_the_organisation_and_normalised_ehr_id(world):
    world.tokens.issue("run", {1: f" {EHR.lower()}0001 "})
    request, = world.service.requests
    assert (request.organisation_id, request.ehr_id) == ("o", f"{EHR}0001")
    assert request.idempotency_key != world.assignment(1).lookup_key


def test_ac03_ac08_active_token_is_reused_without_a_request(world):
    world.tokens.issue("run", ehrs(1, 2))
    before = world.tokens.tokens_for({1, 2, 3})
    world.tokens.issue("run 2", ehrs(1, 2))
    assert len(world.service.requests) == 2
    assert world.tokens.tokens_for({1, 2, 3}) == before and set(before) == {1, 2}
    assert len(set(before.values())) == 2


def test_ac04_same_ehr_id_in_two_organisations(world):
    world.tokens.issue("run", ehrs(1))
    world.issuer(organisation_id="p", source_id="t").issue("run", ehrs(1))
    assert len({a.token for a in world.registry.assignments.values()}) == 2


def test_ec05_two_sources_of_one_organisation_share_a_token(world):
    other = world.issuer(source_id="t")
    world.tokens.issue("run", ehrs(1))
    other.issue("run", {77: f"{EHR}0001"})
    assert len(world.service.requests) == 1
    assert other.tokens_for({77})[77] == world.tokens.tokens_for({1})[1]


@pytest.mark.parametrize("change", [
    {"token": ""}, {"token": None}, {"token": "TKN-1"}, {"token": "TKN-" + "0" * 32 + "\n"},
    {"correlation_id": "other"}, {"status": "FAILED"}, {"service_version": ""},
    {"service_version": f"v {EHR.lower()}0001"}])
def test_ac13_invalid_response_is_refused_and_not_repeated(world, change):
    world.service.answer = lambda request, response: replace(response, **change)
    assert code_of(world.tokens.issue, "run", ehrs(1)) == "TOKEN_INVALID_RESPONSE"
    assert len(world.service.requests) == 1
    assert world.statuses() == ["PENDING"]


def test_ac13_response_of_another_kind_is_refused(world):
    world.service.answer = lambda *_: None
    assert code_of(world.tokens.issue, "run", ehrs(1)) == "TOKEN_INVALID_RESPONSE"


def test_ac11_ac12_timeouts_are_repeated_with_the_same_key(world):
    world.service.lost = [LOST, DOWN]
    world.tokens.issue("run", ehrs(1))
    requests = world.service.requests
    assert len({r.idempotency_key for r in requests}) == 1
    assert len({r.correlation_id for r in requests}) == 3
    assert world.clock.slept == [1, 2]
    assert len(world.service.tokens) == 1


def test_ac11_delay_grows_to_its_limit_with_jitter(world):
    low, high = (world.issuer(uniform=pick) for pick in (min, max))
    assert [round(low._delay(n), 1) for n in (1, 2, 5, 6, 2000)] == [0.8, 1.6, 12.8, 24, 24]
    assert [round(high._delay(n), 1) for n in (1, 2, 5, 6)] == [1.2, 2.4, 19.2, 30]


def test_ac11_attempts_end_and_nothing_new_starts(world):
    world.service.failures = [DOWN] * 99
    with pytest.raises(ExtractionError) as caught:
        world.tokens.issue("run", ehrs(1, 2, 3))
    assert (caught.value.code, caught.value.cause) == ("TOKEN_RETRY_EXHAUSTED",
                                                       "TOKEN_SERVICE_UNAVAILABLE")
    assert len(world.service.requests) == 3        # the first patient only
    assert world.statuses() == ["PENDING"] * 3


@pytest.mark.parametrize("error, code", [
    (ExtractionError("TOKEN_AUTHENTICATION_FAILED"), "TOKEN_AUTHENTICATION_FAILED"),
    (ExtractionError("TOKEN_AUTHORIZATION_FAILED"), "TOKEN_AUTHORIZATION_FAILED"),
    (RuntimeError(f"{EHR}0001"), "TOKEN_SERVICE_UNAVAILABLE")])
def test_fr07_refusal_or_unknown_error_is_not_repeated(world, error, code):
    world.service.failures = [error]
    assert code_of(world.tokens.issue, "run", ehrs(1)) == code
    assert len(world.service.requests) == 1


def test_ac14_collision_keeps_the_first_assignment(world):
    world.tokens.issue("run", ehrs(1))
    token = world.assignment(1).token
    world.service.answer = lambda request, response: replace(response, token=token)
    assert code_of(world.tokens.issue, "run", ehrs(2)) == "TOKEN_COLLISION"
    assert world.assignment(1).status is TokenStatus.ACTIVE
    assert world.statuses() == ["ACTIVE", UNDER]
    assert not world.tokens.ready("run")
    world.service.answer = lambda request, response: response
    assert code_of(world.tokens.issue, "run 2", ehrs(2)) == "TOKEN_PUBLICATION_BLOCKED"
    assert len(world.service.requests) == 2        # never requested again


def test_ac15_mismatch_keeps_the_original_token(world):
    first = "TKN-" + "f" * 32

    def another_worker_was_first(request, response):
        reference, = world.registry.assignments
        world.registry.assignments[reference] = replace(
            world.registry.assignments[reference], status=TokenStatus.ACTIVE, token=first)
        return response
    world.service.answer = another_worker_was_first
    assert code_of(world.tokens.issue, "run", ehrs(1)) == "TOKEN_MISMATCH"
    kept, = world.registry.assignments.values()
    assert (kept.token, kept.status) == (first, UNDER)
    assert world.tokens.tokens_for({1}) == {}


@pytest.mark.parametrize("registry_down", [False, True])
def test_patient_linked_to_another_identity_gets_no_request(world, registry_down):
    world.tokens.issue("run", ehrs(1))
    if registry_down:
        def fail(*_):
            raise RuntimeError(SECRET)
        world.registry.investigate = fail
    assert code_of(world.tokens.issue, "run", {1: f"{EHR}0002"}) == "TOKEN_REGISTRY_CONFLICT"
    assert len(world.service.requests) == 1
    assert world.assignment(1).status is (TokenStatus.ACTIVE if registry_down else UNDER)


def test_invalid_response_is_reported_even_if_its_audit_fails(world):
    def fail(*_):
        raise RuntimeError(SECRET)
    world.registry.record = fail
    world.service.answer = lambda *_: None
    assert code_of(world.tokens.issue, "run", ehrs(1)) == "TOKEN_INVALID_RESPONSE"


@pytest.mark.parametrize("point", ["prepare", "activate", "after activate"])
def test_ac16_registry_write_is_repeated(world, point):
    world.registry.at[point] = RuntimeError(SECRET)
    world.tokens.issue("run", ehrs(1))
    assert world.statuses() == ["ACTIVE"]
    assert len(world.service.requests) == 1
    assert len({a.entry_id for a in world.registry.audits}) == len(world.registry.audits)


def test_ac16_token_that_was_not_saved_is_requested_again(world):
    activate = world.registry.activate

    def fail(*_):
        raise RuntimeError(SECRET)
    world.registry.activate = fail
    assert code_of(world.tokens.issue, "run", ehrs(1)) == "TOKEN_REGISTRY_WRITE_FAILED"
    world.registry.activate = activate
    world.tokens.issue("run 2", ehrs(1))
    first, second = world.service.requests
    assert first.idempotency_key == second.idempotency_key
    assert len(world.service.tokens) == 1


def test_ac05_ec03_workers_competing_for_one_identity_get_one_token():
    world = TokenWorld(parallel=4)
    together = threading.Barrier(2)

    def both_ask(request, response):
        together.wait(timeout=10)
        return response
    world.service.answer = both_ask
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda _: world.issuer().issue("run", ehrs(1)), range(2)))
    assert world.statuses() == ["ACTIVE"]
    assert len(world.service.requests) == 2


def test_parallel_requests_are_limited_and_all_saved():
    world = TokenWorld(parallel=3)
    together = threading.Barrier(3)

    def three_at_once(request, response):
        together.wait(timeout=10)
        return response
    world.service.answer = three_at_once
    world.tokens.issue("run", ehrs(*range(30)))
    assert len(world.tokens.existing(range(30))) == 30


def test_most_serious_failure_is_reported():
    world = TokenWorld(parallel=2)
    together = threading.Barrier(2)

    def answer(request, response):
        together.wait(timeout=10)
        if request.ehr_id.endswith("1"):
            raise ExtractionError("TOKEN_AUTHORIZATION_FAILED")
        return None
    world.service.answer = answer
    assert code_of(world.tokens.issue, "run", ehrs(1, 2)) == "TOKEN_INVALID_RESPONSE"


def test_fr08_pending_request_keeps_its_key_version(world):
    world.tokens.issue("run", ehrs(1))
    world.service.failures = [DOWN] * 3
    code_of(world.tokens.issue, "run", ehrs(2))
    key = world.service.requests[-1].idempotency_key
    rotated = world.issuer({"2": NEW, "1": OLD})
    rotated.issue("run 2", ehrs(1, 2, 3))
    assert world.service.requests[4].idempotency_key == key
    assert sorted(a.key_version for a in world.registry.assignments.values()) == ["1", "1", "2"]


def test_fr13_ac23_every_step_is_audited_without_identifiers(world):
    world.service.lost = [LOST]
    world.tokens.issue("run", ehrs(1))
    audits = world.registry.audits
    assert [a.event for a in audits] == ["PREPARED", "FAILED", "REPEATED", "ISSUED"]
    assert audits[1].result_code == "TOKEN_REQUEST_TIMEOUT"
    assert {a.reference for a in audits} == set(world.registry.assignments)
    for secret in secrets_of(world):
        assert secret not in str([vars(a) for a in audits])


def test_ac22_nothing_sensitive_is_in_a_repr(world):
    world.tokens.issue("run", ehrs(1))
    patient = world.tokens._patient(1, f"{EHR}0001")
    shown = repr([world.service.requests, world.service.token_for(world.service.requests[0]),
                  world.registry.assignments, patient, patient.keys])
    for secret in secrets_of(world):
        assert secret not in shown


def test_monitoring_counts(world):
    world.tokens.issue("run", ehrs(1))
    world.service.lost = [LOST]
    world.tokens.issue("run", ehrs(1, 2))
    counts = world.tokens.counts("run")
    assert {name: counts[name] for name in ("reused", "requested", "issued", "retries")} == {
        "reused": 1, "requested": 3, "issued": 2, "retries": 1}
    assert counts["assignments_active"] == 2 and counts["request_seconds"] >= 0


# Whole runs

def test_ac19_patients_get_tokens_before_dependent_tables(world):
    world.patients(1, 2, 3)
    report = world.run()
    assert report.exit_code == 0
    assert world.matches("person") and world.matches("visit")
    assert set(world.tokens.tokens_for({1, 2, 3})) == {1, 2, 3}
    assert report.token_counts["issued"] == 3


def test_ac17_ac18_failed_requests_keep_the_others_and_resume():
    world = TokenWorld(batch_rows=100)
    world.patients(*range(1, 21))
    world.source.put("device", 1)

    def down_for_the_last(request, response):
        if request.ehr_id.endswith("0020"):
            raise DOWN
        return response
    world.service.answer = down_for_the_last
    report = world.run()
    assert (report.tables["person"].code, report.tables["person"].cause) == (
        "TOKEN_RETRY_EXHAUSTED", "TOKEN_SERVICE_UNAVAILABLE")
    assert report.tables["person"].retries == 0
    assert report.tables["visit"].code == "DEPENDENCY_FAILED"
    assert report.tables["device"].status is S.COMPLETED
    assert report.exit_code == 1
    assert not world.output.committed.get("person") and not world.output.committed.get("visit")
    assert world.state.tables["person"].checkpoint is None
    assert world.statuses().count("ACTIVE") == 19

    world.service.answer = lambda request, response: response
    asked = len(world.service.requests)
    assert world.run().exit_code == 0
    assert len(world.service.requests) == asked + 1
    assert world.matches("person") and world.matches("visit")


def test_ac24_earlier_output_stays_when_a_later_run_fails(world):
    world.patients(1)
    world.run()
    before = world.output.current("visit")
    world.patients(2)
    world.source.put("visit", 10, zone=None)
    world.service.failures = [DOWN] * 3
    assert world.run().exit_code == 1
    assert world.output.current("visit") == before


@pytest.mark.parametrize("answer, code", [
    (lambda request, response: None, "TOKEN_INVALID_RESPONSE"),
    (lambda request, response: replace(response, token="TKN-" + "0" * 32), "TOKEN_COLLISION")])
def test_ac13_ac14_critical_failure_stops_independent_tables(answer, code):
    tables = {name: fakes.TABLES[name] for name in ("person", "device", "zone", "visit")}
    world = TokenWorld(tables=tables)
    world.patients(1, 2)
    world.source.put("device", 1)
    world.source.put("zone", 1)
    world.service.answer = answer
    report = world.run()
    assert report.tables["person"].code == code
    assert {report.tables[t].code for t in ("device", "zone")} == {"TOKEN_PUBLICATION_BLOCKED"}
    assert report.tables["visit"].code == "DEPENDENCY_FAILED"
    assert world.output.committed == {}
    assert [a.severity for a in report.alerts if a.alert_code == code] == ["CRITICAL"]
    assert [a.severity for a in report.alerts].count("CRITICAL") == 1
    assert report.exit_code == 1
    for secret in secrets_of(world):
        assert secret not in repr(report)


def test_fr07_running_unit_finishes_and_no_other_starts():
    world = TokenWorld(max_parallel=4)
    world.patients(1)
    for id in range(1, 6):
        world.source.put("device", id)
    world.service.answer = lambda *_: None
    stopped, record, commit = threading.Event(), world.state.record_audit, world.output.commit

    def record_audit(audit):
        record(audit)
        if audit.table == "person":
            stopped.set()

    def commit_late(unit):
        if unit.table == "device":
            assert stopped.wait(timeout=10)
        commit(unit)
    world.state.record_audit, world.output.commit = record_audit, commit_late
    report = world.run()
    assert report.tables["device"].code == "TOKEN_PUBLICATION_BLOCKED"
    assert world.output.log == [("device", [1, 2])]
    assert world.state.tables["device"].unfinished.after_key == {"id": 2}


def test_ec15_investigation_closes_the_gate_in_later_runs(world):
    world.patients(1, 2)
    world.run()
    world.registry._conflict(world.registry.patients["s", 1], None)
    world.source.put("device", 1)
    world.source.put("visit", 20, zone=None)
    report = world.run()
    assert report.tables["device"].status is S.COMPLETED
    assert (report.tables["visit"].status, report.tables["visit"].code) == (
        S.NOT_READY, "TOKEN_PUBLICATION_BLOCKED")
    assert report.exit_code == 1


def test_ec06_held_patient_gets_no_token_and_blocks_nobody_else(world):
    world.patients(1, 2)
    world.source.put("person", 2, ehr="bad")
    report = world.run()
    assert report.exit_code == 0
    assert [r.ehr_id for r in world.service.requests] == [f"{EHR}0001"]
    assert set(world.output.current("visit")) == {10}
    world.source.put("person", 2, ehr=f"{EHR}0002")
    world.run()
    assert set(world.output.current("visit")) == {10, 20}


def test_ec07_changed_ehr_id_causes_no_request(world):
    world.patients(1)
    world.run()
    world.source.put("person", 1, ehr=f"{EHR}0009")
    world.run()
    assert len(world.service.requests) == 1
    assert next(r for r in world.state.quarantine("person")).reason is Reason.IDENTITY_CONFLICT


def test_late_patient_quarantines_only_its_row(world):
    world.patients(1)
    added = []

    def late(table):
        if table == "visit" and not added:
            added.append(1)
            world.patients(2)
    world.source.on_read = late
    world.run()
    record, = world.state.quarantine("visit")
    assert (record.key, record.reason) == ({"id": 20}, Reason.TOKEN_MISSING)
    world.clock.forward(minutes=31)
    assert world.run().exit_code == 0
    assert world.matches("visit") and not world.state.quarantine("visit")


def test_ec09_deleted_patient_keeps_its_assignment(world):
    world.patients(1)
    world.run()
    token = world.tokens.tokens_for({1})
    world.source.delete("visit", 10)
    world.source.delete("person", 1)
    assert world.run().exit_code == 0
    assert world.tokens.tokens_for({1}) == token and len(world.service.requests) == 1


def test_ec10_pending_request_of_a_deleted_patient_blocks_nothing(world):
    world.patients(1, 2)
    world.service.failures = [DOWN] * 3
    assert world.run().exit_code == 1
    world.source.delete("visit", 10)
    world.source.delete("person", 1)
    assert world.run().exit_code == 0
    assert world.statuses() == ["ACTIVE", "PENDING"]
    assert world.matches("visit")


def test_ec12_window_closing_during_the_token_step(world):
    world.patients(1, 2, 3)

    def close(request, response):
        world.clock.at = fakes.CLOSED_AT
        return response
    world.service.answer = close
    report = world.run()
    assert report.tables["person"].status is S.INCOMPLETE
    assert set(world.output.current("person")) == {1, 2}
    assert report.exit_code == 0


@pytest.mark.parametrize("part, point", [
    ("registry", "prepare"), ("registry", "activate"), ("registry", "after activate"),
    ("output", "stage"), ("output", "commit"), ("output", "after commit"),
    ("state", "quarantine"), ("state", "save")])
def test_fr10_crash_at_any_point_recovers_with_the_same_tokens(world, part, point):
    class Crash(BaseException):
        """Not an Exception, so nothing handles it, as when the process stops."""
    world.patients(1, 2, 3)
    world.source.put("person", 3, ehr="bad")       # so that quarantine is saved too
    getattr(world, part).at[point] = Crash()
    with pytest.raises(Crash):
        world.run()
    world.state.held.clear()
    assert world.run().exit_code == 0
    assert set(world.output.current("person")) == {1, 2}
    assert set(world.output.current("visit")) == {10, 20}
    assert len(world.service.tokens) == 2
    assert len({r.idempotency_key for r in world.service.requests}) == 2


def test_registry_write_failure_exits_5(world):
    world.patients(1)

    def fail(*_):
        raise RuntimeError(SECRET)
    world.registry.activate = fail
    report = world.run()
    assert report.tables["person"].code == "TOKEN_REGISTRY_WRITE_FAILED"
    assert report.exit_code == 5
    assert SECRET not in repr(report)


@pytest.mark.parametrize("point, table", [("find", "person"), ("status", "visit")])
def test_unreadable_registry_stops_the_table(world, point, table):
    world.patients(1)
    world.registry.at[point] = RuntimeError(SECRET)
    report = world.run()
    assert report.tables[table].code == "TOKEN_LOOKUP_FAILED"
    assert SECRET not in repr(report)
