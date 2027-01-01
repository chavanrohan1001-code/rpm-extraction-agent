"""F-06: gives every accepted patient a verified token, through interfaces only.

The service issues tokens and the registry keeps them. Nothing here creates or replaces one.
Each token is saved as soon as it arrives, so a failure loses none that were issued.
"""
import random
import re
import time as clock
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from threading import Event, Lock
from typing import Any, TypeVar

from agent.config.loader import SourceConfig
from agent.core.errors import ExtractionError
from agent.core.interfaces import (Assignment, IdentityKey, IdentityKeys, TokenAudit,
                                   Tokeniser, TokenRegistry, TokenRequest, TokenResponse,
                                   TokenStatus)

T = TypeVar("T")
ISSUED = "ISSUED"
# A guarantee was broken, so no table may start new work.
STOP_RUN_CODES = frozenset({"TOKEN_INVALID_RESPONSE", "TOKEN_COLLISION", "TOKEN_MISMATCH",
                            "TOKEN_REGISTRY_CONFLICT"})


def normalise(ehr_id: str) -> str:
    """The form that is hashed and sent. The source value is not changed."""
    return ehr_id.strip().upper()


@dataclass(frozen=True)
class _Patient:
    patient_id: Any = field(repr=False)
    ehr_id: str = field(repr=False)
    keys: Sequence[IdentityKey]

    def key_of(self, assignment: Assignment) -> IdentityKey | None:
        return next((key for key in self.keys if key.lookup == assignment.lookup_key), None)


class TokenIssuer:
    """PatientTokens for one source. Safe to use from several workers."""

    def __init__(self, source: SourceConfig, tokeniser: Tokeniser, registry: TokenRegistry,
                 keys: IdentityKeys,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 sleep: Callable[[float], None] = clock.sleep,
                 uniform: Callable[[float, float], float] = random.uniform) -> None:
        self._source_id, self._organisation = source.source_id, source.organisation_id
        self._settings = source.tokenisation
        self._pattern = re.compile(source.tokenisation.token_pattern, re.ASCII)
        self._tokeniser, self._registry, self._keys = tokeniser, registry, keys
        self._now, self._sleep, self._uniform = now, sleep, uniform
        self._counts: defaultdict[str, Counter[str]] = defaultdict(Counter)
        self._lock = Lock()

    def ready(self, execution_id: str) -> bool:
        counts = self._registry.status_counts(self._organisation)
        return not counts.get(TokenStatus.UNDER_INVESTIGATION)

    def existing(self, patient_ids: Collection[Any]) -> Collection[Any]:
        return set(self.tokens_for(patient_ids))

    def tokens_for(self, patient_ids: Collection[Any]) -> Mapping[Any, str]:
        found = self._registry.links(self._source_id, patient_ids)
        return {patient: assignment.token for patient, assignment in found.items()
                if assignment.status is TokenStatus.ACTIVE and assignment.token}

    def counts(self, execution_id: str) -> Mapping[str, float]:
        with self._lock:
            counts = dict(self._counts[execution_id])
        statuses = self._registry.status_counts(self._organisation)
        return {**counts, **{f"assignments_{status.lower()}": number
                             for status, number in statuses.items()}}

    def issue(self, execution_id: str, ehr_ids: Mapping[Any, str]) -> None:
        patients = [self._patient(patient, ehr) for patient, ehr in ehr_ids.items()]
        if not patients:
            return
        pending = self._reuse(execution_id, patients)
        halt, failures = Event(), []
        with ThreadPoolExecutor(self._settings.max_parallel_requests) as pool:
            futures = [pool.submit(self._obtain, execution_id, patient, assignment, resumed, halt)
                       for patient, assignment, resumed in pending]
            try:
                failures = [failure for future in futures if (failure := future.result())]
            finally:
                halt.set()             # if this was interrupted, requests in the queue never start
        if failures:
            code, cause = min(failures, key=_seriousness)
            raise ExtractionError(code, cause=cause)

    def _patient(self, patient_id: Any, ehr_id: str) -> _Patient:
        ehr_id = normalise(ehr_id)
        return _Patient(patient_id, ehr_id, self._keys.keys(self._organisation, ehr_id))

    # Reuse

    def _reuse(self, execution_id: str,
               patients: Sequence[_Patient]) -> list[tuple[_Patient, Assignment, bool]]:
        """Settle every patient whose token exists. Return the others with their PENDING
        assignment, and whether it was left by earlier work."""
        found = self._registry.find(self._organisation,
                                    {key.lookup for patient in patients for key in patient.keys})
        links = self._registry.links(self._source_id,
                                     {patient.patient_id for patient in patients})
        held, new = {}, {}
        for patient in patients:
            assignment = next((found[key.lookup] for key in patient.keys
                               if key.lookup in found), None)
            linked = links.get(patient.patient_id)
            # Before any request: otherwise the patient would be given a second token.
            if linked and (assignment is None or linked.reference != assignment.reference):
                code = "TOKEN_REGISTRY_CONFLICT"
                audit = self._audit("CONFLICT", execution_id, linked, code=code)
                self._try_write(execution_id,
                                lambda: self._registry.investigate(linked.reference, audit))
                self._fail(execution_id, code)
            if assignment is None:
                key = patient.keys[0]
                fresh = Assignment(str(uuid.uuid4()), self._organisation, key.lookup, key.version)
                new[key.lookup] = (fresh, self._audit("PREPARED", execution_id, fresh))
            else:
                held[patient.patient_id] = assignment
        if any(a.status is TokenStatus.UNDER_INVESTIGATION for a in held.values()):
            self._fail(execution_id, "TOKEN_PUBLICATION_BLOCKED")

        added = self._write(execution_id, lambda: self._registry.prepare(new)) if new else {}
        pending = []
        for patient in patients:
            resumed = patient.patient_id in held
            assignment = held.get(patient.patient_id) or added[patient.keys[0].lookup]
            if assignment.status is TokenStatus.PENDING:
                pending.append((patient, assignment, resumed))
                continue
            if assignment.status is not TokenStatus.ACTIVE:    # found by another worker just now
                self._fail(execution_id, "TOKEN_PUBLICATION_BLOCKED")
            if patient.patient_id not in links:
                self._link(execution_id, patient, assignment)
            self._count(execution_id, "reused")
        return pending

    def _link(self, execution_id: str, patient: _Patient, assignment: Assignment) -> None:
        audit = self._audit("LINKED", execution_id, assignment)
        code = self._write(execution_id, lambda: self._registry.link(
            assignment.reference, self._source_id, patient.patient_id, audit))
        if code:
            self._fail(execution_id, code)

    # Requests

    def _obtain(self, execution_id: str, patient: _Patient, assignment: Assignment,
                resumed: bool, halt: Event) -> tuple[str, str | None] | None:
        """Get and save one token. Returns the code and cause of a failure, and stops the rest."""
        if halt.is_set():
            return None
        try:
            response = self._request(execution_id, patient, assignment, resumed)
            audit = self._audit("ISSUED", execution_id, assignment, response.correlation_id,
                                service_version=response.service_version)
            code = self._write(execution_id, lambda: self._registry.activate(
                assignment.reference, response.token, response.service_version,
                self._source_id, patient.patient_id, audit))
            if code:
                self._fail(execution_id, code)
            self._count(execution_id, "issued")
            return None
        except ExtractionError as error:
            failure = error.code, error.cause
        except Exception:              # its text could hold the request, so it is not kept
            failure = "TOKEN_LOOKUP_FAILED", None
        halt.set()
        return failure

    def _request(self, execution_id: str, patient: _Patient, assignment: Assignment,
                 resumed: bool) -> TokenResponse:
        key = patient.key_of(assignment)
        attempts = self._settings.retry.max_attempts
        for attempt in range(1, attempts + 1):
            request = TokenRequest(self._organisation, patient.ehr_id, key.idempotency,
                                   str(uuid.uuid4()))
            if resumed or attempt > 1:
                repeated = self._audit("REPEATED", execution_id, assignment,
                                       request.correlation_id)
                self._write(execution_id, lambda: self._registry.record(repeated))
            self._count(execution_id, "requested")
            self._count(execution_id, "retries", attempt > 1)
            started = clock.monotonic()
            code, retryable, response = None, False, None
            try:
                response = self._tokeniser.token_for(request)
            except ExtractionError as error:
                code, retryable = error.code, error.retryable
            except Exception:
                code = "TOKEN_SERVICE_UNAVAILABLE"             # unknown, so not tried again
            self._count(execution_id, "request_seconds", clock.monotonic() - started)
            if code is None:
                if self._is_valid(request, response):
                    return response
                code = "TOKEN_INVALID_RESPONSE"
            failed = self._audit("FAILED", execution_id, assignment, request.correlation_id, code)
            self._try_write(execution_id, lambda: self._registry.record(failed))
            if not retryable:
                self._fail(execution_id, code)
            if attempt < attempts:
                self._sleep(self._delay(attempt))
        self._fail(execution_id, "TOKEN_RETRY_EXHAUSTED", code)

    def _is_valid(self, request: TokenRequest, response: Any) -> bool:
        if not isinstance(response, TokenResponse):
            return False
        values = (response.token, response.correlation_id, response.status,
                  response.service_version)
        return (all(isinstance(value, str) and value for value in values)
                and not any(request.ehr_id in value.upper() for value in values)
                and response.status == ISSUED
                and response.correlation_id == request.correlation_id
                and self._pattern.fullmatch(response.token) is not None)

    # Helpers

    def _delay(self, attempt: int) -> float:
        retry = self._settings.retry
        delay = retry.initial_delay_seconds
        for _ in range(attempt - 1):   # not a power, which could overflow
            delay = min(delay * retry.backoff_multiplier, retry.max_delay_seconds)
        return min(delay * self._uniform(1 - retry.jitter, 1 + retry.jitter),
                   retry.max_delay_seconds)

    def _write(self, execution_id: str, work: Callable[[], T]) -> T:
        """Repeat a registry write. Every one is safe to repeat."""
        attempts = self._settings.retry.max_attempts
        for attempt in range(1, attempts + 1):
            try:
                return work()
            except Exception:          # its text could hold a token, so it is not kept
                pass
            if attempt < attempts:
                self._sleep(self._delay(attempt))
        self._fail(execution_id, "TOKEN_REGISTRY_WRITE_FAILED")

    def _try_write(self, execution_id: str, work: Callable[[], None]) -> None:
        """For a write about a failure, which must not hide that failure by failing too."""
        try:
            self._write(execution_id, work)
        except ExtractionError:
            pass

    def _audit(self, event: str, execution_id: str, assignment: Assignment,
               correlation_id: str | None = None, code: str | None = None,
               service_version: str | None = None) -> TokenAudit:
        return TokenAudit(str(uuid.uuid4()), event, self._now(), execution_id,
                          assignment.reference, correlation_id, assignment.key_version,
                          service_version or assignment.service_version, code)

    def _fail(self, execution_id: str, code: str, cause: str | None = None) -> None:
        self._count(execution_id, f"failed_{code}")
        raise ExtractionError(code, cause=cause)

    def _count(self, execution_id: str, name: str, amount: float = 1) -> None:
        with self._lock:
            self._counts[execution_id][name] += amount


def _seriousness(failure: tuple[str, str | None]) -> int:
    code = failure[0]
    return 0 if code in STOP_RUN_CODES else 1 if code == "TOKEN_REGISTRY_WRITE_FAILED" else 2
