"""F-04, F-05, F-06: extracts and validates one table through interfaces only.

A unit is read in one snapshot, and its rows are checked. Accepted patients get tokens. What
passes is staged and committed, then what was rejected is saved, then progress. A crash at any
point leaves the unit to be repeated, never skipped.
"""
import uuid
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from enum import StrEnum
from threading import Event
from typing import Any, TypeVar

from agent.config.loader import Config
from agent.core.errors import ConnectorError, ExtractionError
from agent.core.interfaces import (Change, Connector, ExtractedRecord, ExtractionAudit,
                                   IdentityRegistry, Output, Pass, PatientTokens,
                                   QuarantineRecord, Reason, Row, StateStore, TableState,
                                   Tracking, Unit, ValidationAttempt)
from agent.core.schema import RunContext, SchemaReport, Status, recheck_schema
from agent.core.tokens import STOP_RUN_CODES
from agent.core.validate import broken_rules, first, has_type, unusable

T = TypeVar("T")
Rejected = tuple[ExtractedRecord, Reason]
Passed = tuple[tuple[Any, ...], int | None, bool]    # key values, version, physically deleted
ATTEMPTS = 3
BACKOFF_SECONDS = 2.0
_OPERATIONS = {"I": "INSERT", "U": "UPDATE", "D": "DELETE"}


class TableStatus(StrEnum):
    COMPLETED = "COMPLETED"
    INCOMPLETE = "INCOMPLETE"      # the window closed first; the next run continues
    NOT_READY = "NOT_READY"        # a prerequisite did not finish
    FAILED = "FAILED"
    BLOCKED = "BLOCKED"            # a prerequisite failed


@dataclass(frozen=True)
class Services:
    config: Config
    run: RunContext
    schema: SchemaReport
    output: Output
    state: StateStore
    tokens: PatientTokens
    identities: IdentityRegistry
    window_open: Callable[[], bool]
    now: Callable[[], datetime]            # with a time zone
    sleep: Callable[[float], None]
    stop: Event = field(default_factory=Event)     # set when no table may start new work


@dataclass(frozen=True)
class TableResult:
    """What happened to one table. Holds no row values or keys."""
    status: TableStatus
    code: str | None = None                # why it did not complete
    cause: str | None = None               # the code behind it, if any
    retries: int = 0                       # repeated units
    token_retries: int = 0
    checkpoint_version: int | None = None
    source_version: int | None = None
    oldest_version: int | None = None      # the checkpoint expires when this passes it
    audit: ExtractionAudit | None = None
    newly_quarantined: Mapping[str, int] = field(default_factory=dict)      # by reason
    review_due: int = 0                    # records that reached the review age in this run


def extract_table(services: Services, connector: Connector, table: str) -> TableResult:
    """Extract one table as far as the window allows. Failures are returned, not raised."""
    work = _TableWork(services, connector, table)
    started_at = services.now()
    status, code, cause = TableStatus.FAILED, None, None
    try:
        with _lease(services, table):
            status = TableStatus.COMPLETED if work.run() else TableStatus.INCOMPLETE
        if work.limit_exceeded:
            status, code = TableStatus.FAILED, "QUARANTINE_LIMIT_EXCEEDED"
    except (ExtractionError, ConnectorError) as error:
        status, code, cause = TableStatus.FAILED, error.code, getattr(error, "cause", None)
        if code in STOP_RUN_CODES:
            services.stop.set()
    except Exception:              # its text could hold row values, so it is not kept
        status, code = TableStatus.FAILED, "UNEXPECTED_ERROR"
    audit = work.audit(status, code, started_at)
    try:
        _guarded("STATE_FAILED", table, lambda: services.state.record_audit(audit))
    except ExtractionError as error:
        if code is None:
            status, code = TableStatus.FAILED, error.code
            audit = replace(audit, status=status.value, error_code=code)
    seen = work.tracking
    return TableResult(status, code, cause, work.retries, work.token_retries,
                       work.checkpoint_version, seen and seen.version,
                       seen and seen.oldest_version, audit,
                       dict(work.newly_quarantined), work.review_due)


class _TableWork:
    def __init__(self, services: Services, connector: Connector, table: str) -> None:
        settings = services.config.source.extraction
        self._services = services
        self._connector = connector
        self._table = table
        self._config = services.config.classification.tables[table]
        self._deleted_column = services.config.classification.logical_delete_column
        self._limit = settings.batch_rows
        # What the limit covers besides source reads is open (F-04 document, section 13).
        # To cover staging and commit too, check the time in _write.
        self._max_seconds = settings.max_batch_duration_minutes * 60
        self._token_retry = settings.token_retry
        self._is_referenced = table in services.config.classification.referenced_tables
        self._quarantine: dict[tuple[Any, ...], QuarantineRecord] = {}
        self.counts: Counter[str] = Counter()
        self.rejected: Counter[str] = Counter()            # by reason
        self.newly_quarantined: Counter[str] = Counter()   # without versions already held
        self.review_due = 0
        self.retries = self.token_retries = 0
        self.limit_exceeded = False
        self.tracking: Tracking | None = None
        self.starting_version: int | None = None
        self.ending_version: int | None = None
        self.checkpoint_version: int | None = None
        self.checkpoint_moved = False

    def run(self) -> bool:
        """Return False if the window closed before the work was finished."""
        self._quarantine = {
            self._identity(record.key): record
            for record in self._state(lambda: list(self._services.state.quarantine(self._table)))}
        finished = self._full() if self._config.mode == "full" else self._tracked()
        if finished:
            self._flag_for_review()
        return finished

    def _may_start(self) -> bool:
        """Ask before every unit. False if the window has closed."""
        if self._services.stop.is_set():
            raise ExtractionError("TOKEN_PUBLICATION_BLOCKED", self._table)
        return self._services.window_open()

    def _tracked(self) -> bool:
        state = self._state(lambda: self._services.state.load(self._table))
        if state is not None and state.checkpoint is not None:
            self.checkpoint_version = self._connector.version_of(state.checkpoint)
        if state is None:
            if not self._may_start():
                return False
            if self._is_referenced:
                self._state(lambda: self._services.state.replace_accepted(self._table, ()))
            # Saved before any row is read, so later changes are not missed.
            start = self._attempt(self._where_now).position
            state = self._save(None, TableState(None, Pass("initial", start, start)))
        if state.unfinished:
            state = self._pass(state, state.unfinished)
            if state is None:
                return False
        if state.checkpoint is None:
            raise ExtractionError("STATE_FAILED", self._table)      # neither done nor under way
        state = self._pass(state, Pass("changes", state.checkpoint, None))
        return state is not None and self._retry_quarantined()

    def audit(self, status: TableStatus, code: str | None,
              started_at: datetime) -> ExtractionAudit:
        run, counts = self._services.run, self.counts
        return ExtractionAudit(
            run.execution_id, run.config_version, self._table, self._config.mode, status.value,
            code, self.checkpoint_moved, self.starting_version, self.ending_version,
            counts["records"], counts["INSERT"], counts["UPDATE"], counts["DELETE"],
            counts["logical"], self.rejected.total(), dict(self.rejected),
            counts["released"], counts["deletion_records"], started_at, self._services.now())

    # Full tables

    def _full(self) -> bool:
        if not self._may_start():
            return False
        failure = None
        try:
            keys, rejected = self._attempt(self._full_unit)
        except (ExtractionError, ConnectorError) as error:
            failure = getattr(error, "cause", None) or error.code
        except Exception:
            failure = "UNEXPECTED_ERROR"
        if failure:
            raise ExtractionError("FULL_EXTRACTION_FAILED", self._table, cause=failure)
        # Outside the handler above: the table is published, whatever happens to this.
        self.rejected.update(reason.value for _, reason in rejected)
        if self._is_referenced:
            self._state(lambda: self._services.state.replace_accepted(
                self._table, [identity[0] for identity in keys]))
        bad = {self._identity(record.record_key) for record, _ in rejected}
        self._settle([(identity, None, identity not in keys)
                      for identity in self._quarantine if identity not in bad], rejected)
        return True

    def _full_unit(self) -> tuple[set[tuple[Any, ...]], list[Rejected]]:
        """Every page comes from one snapshot. The valid rows are published together or not at
        all. Returns their keys, and the rejected rows."""
        unit, counts, after_key = self._unit(), Counter(), None
        accepted, rejected = set(), []
        try:
            with self._connector.snapshot(self._max_seconds) as snapshot:
                while True:
                    rows = snapshot.rows(self._table, after_key, self._limit)
                    keys = [self._key(row) for row in rows]
                    self._check_page(keys, after_key)
                    records, refused = self._validate([self._record(None, None, key, row)
                                                       for key, row in zip(keys, rows)])
                    accepted.update(self._identity(record.record_key) for record in records)
                    rejected += refused
                    self._stage(unit, records)
                    counts += _count(records)
                    if len(rows) < self._limit:
                        break
                    after_key = keys[-1]
            self._finish(unit, counts["records"], self._services.output.publish)
        except BaseException:
            self._discard(unit)
            raise
        self.counts += counts
        return accepted, rejected

    # Change-tracked tables

    def _where_now(self) -> Tracking:
        with self._connector.snapshot(self._max_seconds) as snapshot:
            self.tracking = snapshot.tracking(self._table)
            return self.tracking

    def _pass(self, state: TableState, work: Pass) -> TableState | None:
        """Commit units until the pass is complete. None if the window closed first."""
        if self.starting_version is None:
            self.starting_version = self._connector.version_of(work.start)
        while True:
            if not self._may_start():
                return None
            work, records, rejected, last = self._attempt(lambda: self._change_unit(work))
            self.rejected.update(reason.value for _, reason in rejected)
            self._save_accepted(records)
            self._settle(self._passed(records), rejected)
            if last:
                state = self._save(state, TableState(work.target))
                self.checkpoint_moved = True
                self.ending_version = self._connector.version_of(work.target)
                self.checkpoint_version = self.ending_version
                return state
            state = self._save(state, TableState(state.checkpoint, work))

    def _change_unit(self, work: Pass) -> tuple[Pass, list[ExtractedRecord],
                                                list[Rejected], bool]:
        table, start = self._table, work.start
        with self._connector.snapshot(self._max_seconds) as snapshot:
            snapshot.require_valid(table, start)
            self.tracking = snapshot.tracking(table)
            target = work.target or self.tracking.position      # the first unit fixes it
            if work.kind == "initial":
                version = self._connector.version_of(start)
                found = [self._record(None, version, self._key(row), row)
                         for row in snapshot.rows(table, work.after_key, self._limit)]
                snapshot.require_valid(table, start)
            else:
                found = [self._changed(change) for change in
                         snapshot.changes(table, start, work.after_key, self._limit)]
        keys = [record.record_key for record in found]
        self._check_page(keys, work.after_key)
        records, rejected = self._validate(found)
        self._issue_tokens(records)
        # Without its row, so that an earlier version is no longer active and no value gets out.
        self._write(records + [replace(record, row=None) for record, _ in rejected
                               if record.is_deleted is True])
        return (replace(work, target=target, after_key=keys[-1] if keys else work.after_key),
                records, rejected, len(found) < self._limit)

    # Validation

    def _validate(self, found: Sequence[ExtractedRecord]) -> tuple[list[ExtractedRecord],
                                                                   list[Rejected]]:
        """Split into accepted and rejected records. Deletes have no row to check."""
        rows = {n: record.row for n, record in enumerate(found) if record.row is not None}
        reasons, broken = self._check("VALIDATION_ENGINE_ERROR", lambda: self._own_rules(rows))
        usable = {n: rows[n] for n in broken}
        for lookup in (self._patient_reasons, self._reference_reasons, self._identity_reasons):
            for n, reason in lookup(usable):
                broken[n].add(reason)
        order = self._services.config.classification.reason_order
        for n, codes in broken.items():
            if codes:
                reasons[n] = first(order, codes)
        # Last, so that a patient rejected for another reason does not take an EHR-ID.
        reasons.update(self._register({n: row for n, row in usable.items() if n not in reasons}))
        return ([record for n, record in enumerate(found) if n not in reasons],
                [(record, reasons[n]) for n, record in enumerate(found) if n in reasons])

    def _own_rules(self, rows: Mapping[int, Row]) -> tuple[dict[int, Reason],
                                                           dict[int, set[Reason]]]:
        """The reasons of rows with unusable values, and the rules each other row breaks."""
        reasons, broken = {}, {}
        for n, row in rows.items():
            reason = unusable(self._config, row)
            if reason:
                reasons[n] = reason
            else:
                broken[n] = broken_rules(self._config, row)
        return reasons, broken

    def _patient_reasons(self, rows: Mapping[int, Row]) -> list[tuple[int, Reason]]:
        column = self._config.patient_key
        if column is None or self._config.holds_patients:
            return []
        # An empty reference names no patient, so it is left to the column rules.
        patients = {row[column] for row in rows.values() if row[column] is not None}
        held = self._held(patients)
        missing = patients - held
        if missing:
            missing -= set(self._check("TOKEN_LOOKUP_FAILED",
                                       lambda: self._services.tokens.existing(set(missing))))
        return ([(n, Reason.PATIENT_HELD) for n, row in rows.items() if row[column] in held]
                + [(n, Reason.TOKEN_MISSING) for n, row in rows.items() if row[column] in missing])

    def _held(self, patients: set[Any]) -> set[Any]:
        table = self._services.config.classification.patient_table
        return set(self._state(lambda: self._services.state.held_patients(table, patients))
                   ) if patients else set()

    def _reference_reasons(self, rows: Mapping[int, Row]) -> list[tuple[int, Reason]]:
        found = []
        for name, column in self._config.columns.items():
            parent = column.rules.references
            keys = {row[name] for row in rows.values() if row[name] is not None}
            if parent is None or not keys:
                continue
            missing = keys - set(self._state(
                lambda: self._services.state.accepted(parent, keys)))
            found += [(n, Reason.REFERENCE_NOT_FOUND) for n, row in rows.items()
                      if row[name] in missing]
        return found

    def _identity_reasons(self, rows: Mapping[int, Row]) -> list[tuple[int, Reason]]:
        ehr = self._config.ehr_column
        present = {n: row for n, row in rows.items() if ehr and row[ehr] and row[ehr].strip()}
        return self._identities(present, self._services.identities.check)

    def _register(self, rows: Mapping[int, Row]) -> list[tuple[int, Reason]]:
        return self._identities(rows, self._services.identities.register)

    def _identities(self, rows: Mapping[int, Row],
                    ask: Callable[[Mapping[Any, str]], Mapping[Any, Reason]]
                    ) -> list[tuple[int, Reason]]:
        ehr, patient = self._config.ehr_column, self._config.patient_key
        if ehr is None or not rows:
            return []
        conflicts = self._check("IDENTITY_CHECK_FAILED", lambda: dict(
            ask({row[patient]: row[ehr] for row in rows.values()})))
        return [(n, conflicts[row[patient]]) for n, row in rows.items()
                if row[patient] in conflicts]

    def _issue_tokens(self, records: Sequence[ExtractedRecord]) -> None:
        """Nothing in a unit is staged until every accepted patient in it has a token."""
        ehr, patient = self._config.ehr_column, self._config.patient_key
        rows = [record.row for record in records if record.row is not None]
        if ehr is None or not rows:
            return
        self._check("TOKEN_LOOKUP_FAILED", lambda: self._services.tokens.issue(
            self._services.run.execution_id, {row[patient]: row[ehr] for row in rows}))

    # Quarantine

    def _settle(self, passed: Iterable[Passed], rejected: Sequence[Rejected],
                retry: bool = False) -> None:
        """Save what validation decided. Runs after the commit and before progress is saved, so
        that no record is lost."""
        changed, attempts = [], []
        for record, reason in rejected:
            earlier = self._quarantine.get(self._identity(record.record_key))
            if earlier and _is_older(record.change_version, earlier.change_version):
                continue
            entry = self._entry(record, reason, earlier, retry)
            if not earlier or earlier.change_version != record.change_version:
                self.newly_quarantined[reason.value] += 1
            changed.append(entry)
            attempts.append(self._attempted(entry, reason.value))
        for identity, version, deleted in passed:
            earlier = self._quarantine.get(identity)
            if not earlier or _is_older(version, earlier.change_version):
                continue
            # Deleting a held patient does not settle why the patient was held.
            stays = deleted and self._config.holds_patients
            run = self._services.run
            entry = replace(
                earlier, last_validated_at=self._services.now(), last_execution_id=run.execution_id,
                config_version=run.config_version, config_sha256=run.config_sha256,
                last_retry_at=self._services.now() if retry else earlier.last_retry_at,
                status=earlier.status if stays else "RESOLVED")
            changed.append(entry)
            attempts.append(replace(self._attempted(entry, "DELETED" if deleted else "ACCEPTED"),
                                    change_version=version))
            self.counts["released"] += not deleted
        self._update_quarantine(changed, attempts)

    def _entry(self, record: ExtractedRecord, reason: Reason, earlier: QuarantineRecord | None,
               retry: bool) -> QuarantineRecord:
        run, now = self._services.run, self._services.now()
        same = earlier is not None and earlier.reason is reason
        count = earlier.retry_count if same else 0
        status = earlier.status if same else "OPEN"
        if retry and same and reason is Reason.TOKEN_MISSING:
            count += 1
            if count >= self._token_retry.max_attempts:
                status, self.limit_exceeded = "LIMIT_EXCEEDED", True
        return QuarantineRecord(
            self._services.config.source.source_id, self._table, record.record_key,
            self._patient_of(record), reason, record.change_version, record.source_operation,
            record.is_deleted if isinstance(record.is_deleted, bool) else None,
            earlier.first_failed_at if earlier else now, now, run.execution_id,
            run.config_version, run.config_sha256,
            now if retry else earlier.last_retry_at if same else None, count,
            earlier.review_due if earlier else False, status)

    def _patient_of(self, record: ExtractedRecord) -> Any:
        """The patient a row names, unless the value is not a usable one."""
        column = self._config.patient_key
        value = record.row[column] if column else None
        return value if value is not None and has_type(self._config.columns[column].type,
                                                       value) else None

    def _attempted(self, entry: QuarantineRecord, outcome: str) -> ValidationAttempt:
        return ValidationAttempt(entry.source_id, entry.table, entry.key, entry.change_version,
                                 outcome, entry.last_validated_at, entry.last_execution_id,
                                 entry.config_version)

    def _update_quarantine(self, changed: Sequence[QuarantineRecord],
                           attempts: Sequence[ValidationAttempt]) -> None:
        if not changed:
            return
        self._state(lambda: self._services.state.save_quarantine(changed, attempts))
        for record in changed:
            self._quarantine[self._identity(record.key)] = record
            if record.status == "RESOLVED":
                del self._quarantine[self._identity(record.key)]

    def _save_accepted(self, records: Sequence[ExtractedRecord]) -> None:
        """Keep the keys that rows of other tables may refer to."""
        if not records or not self._is_referenced:
            return
        added = [record.record_key[self._config.key[0]] for record in records
                 if record.source_operation != "DELETE"]
        removed = [record.record_key[self._config.key[0]] for record in records
                   if record.source_operation == "DELETE"]
        self._state(lambda: self._services.state.update_accepted(self._table, added, removed))

    def _retry_quarantined(self) -> bool:
        due = self._due()
        for start in range(0, len(due), self._limit):
            if not self._may_start():
                return False
            batch = due[start:start + self._limit]
            records, passed, rejected = self._attempt(lambda: self._retry_unit(batch))
            self.token_retries += sum(r.reason is Reason.TOKEN_MISSING for r in batch)
            self._save_accepted(records)
            self._settle(passed, rejected, retry=True)
        return True

    def _due(self) -> list[QuarantineRecord]:
        """Open records whose reason may have gone since the run that last tried them."""
        run, now = self._services.run, self._services.now()
        wait = timedelta(minutes=self._token_retry.retry_after_minutes)
        waiting = [record for record in self._quarantine.values()
                   if record.status == "OPEN" and record.last_execution_id != run.execution_id]
        held = self._held({record.patient_id for record in waiting
                           if record.reason is Reason.PATIENT_HELD})

        def is_due(record: QuarantineRecord) -> bool:
            if record.reason is Reason.TOKEN_MISSING:
                return now - (record.last_retry_at or record.first_failed_at) >= wait
            if record.reason is Reason.PATIENT_HELD:
                return record.patient_id not in held
            if record.reason is Reason.REFERENCE_NOT_FOUND:
                return True
            # A corrected row arrives as a change. Otherwise only new rules can help.
            return record.config_sha256 != run.config_sha256
        return sorted(filter(is_due, waiting), key=lambda record: self._identity(record.key))

    def _retry_unit(self, batch: Sequence[QuarantineRecord]
                    ) -> tuple[list[ExtractedRecord], list[Passed], list[Rejected]]:
        """Read the current rows, and keep the version and operation that were rejected."""
        with self._connector.snapshot(self._max_seconds) as snapshot:
            rows = [snapshot.row(self._table, record.key) for record in batch]
        found = [self._record("DELETE" if row is None else record.source_operation,
                              record.change_version, record.key, row)
                 for record, row in zip(batch, rows)]
        records, rejected = self._validate(found)
        self._issue_tokens(records)
        passed = self._passed(records)
        if self._config.holds_patients:        # the change pass delivers the delete itself
            records = [record for record in records if record.row is not None]
        self._write(sorted(records, key=self._release_order))
        return records, passed, rejected

    def _release_order(self, record: ExtractedRecord) -> tuple[Any, ...]:
        name = self._config.event_time
        at = record.row[name] if name and record.row is not None else None
        return (at is None, *([at] if at is not None else []), *self._identity(record.record_key))

    def _flag_for_review(self) -> None:
        now = self._services.now()
        limit = timedelta(days=self._services.config.source.quarantine.review_after_days)
        overdue = [replace(record, review_due=True) for record in self._quarantine.values()
                   if not record.review_due and now - record.first_failed_at >= limit]
        self._update_quarantine(overdue, [])
        self.review_due = len(overdue)

    # Output

    def _write(self, records: Sequence[ExtractedRecord]) -> None:
        if not records:
            self._require_same_schema()
            return
        unit = self._unit()
        try:
            self._stage(unit, records)
            self._finish(unit, len(records), self._services.output.commit)
        except BaseException:
            self._discard(unit)
            raise
        self.counts += _count(records)

    def _stage(self, unit: Unit, records: Sequence[ExtractedRecord]) -> None:
        _guarded("OUTPUT_COMMIT_FAILED", self._table,
                 lambda: self._services.output.stage(unit, records))

    def _finish(self, unit: Unit, count: int, finish: Callable[[Unit], None]) -> None:
        _guarded("OUTPUT_COMMIT_FAILED", self._table,
                 lambda: self._services.output.validate(unit, count))
        self._require_same_schema()
        _guarded("OUTPUT_COMMIT_FAILED", self._table, lambda: finish(unit))

    def _discard(self, unit: Unit) -> None:
        try:
            self._services.output.discard(unit)
        except Exception:
            pass       # staged work is never committed later; the first failure matters more

    def _require_same_schema(self) -> None:
        services = self._services
        report = recheck_schema(self._connector, services.config, services.schema,
                                [self._table], services.run)
        if report.tables[self._table] is not Status.PASSED:
            alert = next(a for a in reversed(report.alerts) if a.table_name == self._table)
            raise ExtractionError(alert.alert_code, self._table, cause=alert.connector_code)

    # Helpers

    def _attempt(self, work: Callable[[], T]) -> T:
        """Repeat a whole unit, in a new snapshot, if the source failure can pass."""
        attempt = 1
        while True:
            try:
                return work()
            except (ConnectorError, ExtractionError) as error:
                if not error.retryable or attempt >= ATTEMPTS:
                    raise
            self._services.sleep(BACKOFF_SECONDS * 2 ** (attempt - 1))
            self.retries += 1
            attempt += 1

    def _check(self, code: str, work: Callable[[], T]) -> T:
        return _guarded(code, self._table, work)

    def _state(self, work: Callable[[], T]) -> T:
        return _guarded("STATE_FAILED", self._table, work)

    def _save(self, expected: TableState | None, new: TableState) -> TableState:
        self._state(lambda: self._services.state.save(self._table, expected, new))
        return new

    def _unit(self) -> Unit:
        return Unit(str(uuid.uuid4()), self._table, self._services.run.execution_id)

    def _key(self, row: Row) -> Row:
        return {name: row[name] for name in self._config.key}

    def _identity(self, key: Row) -> tuple[Any, ...]:
        return tuple(key[name] for name in self._config.key)

    def _passed(self, records: Sequence[ExtractedRecord]) -> list[Passed]:
        return [(self._identity(record.record_key), record.change_version,
                 record.source_operation == "DELETE") for record in records]

    def _check_page(self, keys: Sequence[Row], after_key: Row | None) -> None:
        """Order cannot be checked here, because the source decides how text sorts."""
        found = {self._identity(key) for key in keys}
        if (len(keys) > self._limit or len(found) != len(keys)
                or (after_key is not None and self._identity(after_key) in found)):
            raise ExtractionError("PAGINATION_FAILED", self._table, retryable=True)

    def _changed(self, change: Change) -> ExtractedRecord:
        return self._record(_OPERATIONS[change.operation], change.version, change.key, change.row)

    def _record(self, operation: Any, version: int | None, key: Row,
                row: Row | None) -> ExtractedRecord:
        run = self._services.run
        return ExtractedRecord(
            self._table, key, operation, version,
            None if row is None else row[self._deleted_column], self._services.now(),
            run.execution_id, run.config_version, row)


@contextmanager
def _lease(services: Services, table: str) -> Iterator[None]:
    owner = f"{services.run.execution_id}/{uuid.uuid4()}"
    lease = _guarded("STATE_FAILED", table, lambda: services.state.lease(table, owner))
    _guarded("STATE_FAILED", table, lease.__enter__)
    try:
        yield
    finally:
        _guarded("STATE_FAILED", table, lambda: lease.__exit__(None, None, None))


def _count(records: Sequence[ExtractedRecord]) -> Counter[str]:
    rows = [record for record in records if not record.is_deletion_record]
    counts = Counter(record.source_operation for record in rows if record.source_operation)
    counts["records"] = len(rows)
    counts["deletion_records"] = len(records) - len(rows)
    counts["logical"] = sum(record.is_deleted is True for record in rows)
    return counts


def _is_older(version: int | None, other: int | None) -> bool:
    """Rows of a full table have no version: each run reads the current ones."""
    return version is not None and other is not None and version < other


def _guarded(code: str, table: str, work: Callable[[], T]) -> T:
    """Turn an unknown failure of a replaceable part into a code."""
    try:
        return work()
    except ExtractionError:
        raise
    except Exception:
        pass
    # Raised outside the handler, because the original could hold row values.
    raise ExtractionError(code, table)
