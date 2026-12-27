"""F-04: extracts one table through interfaces only.

A unit is read in one snapshot and then staged, validated, committed and recorded, in that
order. A crash at any point leaves the unit to be repeated, never skipped.
"""
import uuid
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, TypeVar

from agent.config.loader import Config
from agent.core.errors import ConnectorError, ExtractionError
from agent.core.interfaces import (Change, Connector, ExtractedRecord, ExtractionAudit, Output,
                                   Pass, PatientTokens, QuarantineRecord, Row, StateStore,
                                   TableState, Tracking, Unit)
from agent.core.schema import RunContext, SchemaReport, Status, recheck_schema

T = TypeVar("T")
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
    window_open: Callable[[], bool]
    now: Callable[[], datetime]            # with a time zone
    sleep: Callable[[float], None]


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
                       seen and seen.oldest_version, audit)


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
        self._quarantine: dict[tuple[Any, ...], QuarantineRecord] = {}
        self.counts: Counter[str] = Counter()
        self.retries = self.token_retries = 0
        self.limit_exceeded = False
        self.tracking: Tracking | None = None
        self.starting_version: int | None = None
        self.ending_version: int | None = None
        self.checkpoint_version: int | None = None
        self.checkpoint_moved = False

    def run(self) -> bool:
        """Return False if the window closed before the work was finished."""
        if self._config.mode == "full":
            return self._full()
        self._quarantine = {
            self._identity(record.key): record
            for record in self._state(lambda: list(self._services.state.quarantine(self._table)))}
        state = self._state(lambda: self._services.state.load(self._table))
        if state is not None and state.checkpoint is not None:
            self.checkpoint_version = self._connector.version_of(state.checkpoint)
        if state is None:
            if not self._services.window_open():
                return False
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
            counts["logical"], counts["quarantined"], started_at, self._services.now())

    # Full tables

    def _full(self) -> bool:
        if not self._services.window_open():
            return False
        failure = None
        try:
            self._attempt(self._full_unit)
        except (ExtractionError, ConnectorError) as error:
            failure = getattr(error, "cause", None) or error.code
        except Exception:
            failure = "UNEXPECTED_ERROR"
        if failure:
            raise ExtractionError("FULL_EXTRACTION_FAILED", self._table, cause=failure)
        return True

    def _full_unit(self) -> None:
        """Every page comes from one snapshot, so the table is published whole or not at all."""
        unit, counts, after_key = self._unit(), Counter(), None
        try:
            with self._connector.snapshot(self._max_seconds) as snapshot:
                while True:
                    rows = snapshot.rows(self._table, after_key, self._limit)
                    keys = [self._key(row) for row in rows]
                    self._check_page(keys, after_key)
                    records = [self._record(None, None, key, row)
                               for key, row in zip(keys, rows)]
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
            if not self._services.window_open():
                return None
            work, records, held, last = self._attempt(lambda: self._change_unit(work))
            self._save_quarantine(records, held)
            if last:
                state = self._save(state, TableState(work.target))
                self.checkpoint_moved = True
                self.ending_version = self._connector.version_of(work.target)
                self.checkpoint_version = self.ending_version
                return state
            state = self._save(state, TableState(state.checkpoint, work))

    def _change_unit(self, work: Pass) -> tuple[Pass, list[ExtractedRecord],
                                                list[ExtractedRecord], bool]:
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
        records, held = self._separate(found)
        self._write(records)
        self.counts["quarantined"] += len(held)
        return (replace(work, target=target, after_key=keys[-1] if keys else work.after_key),
                records, held, len(found) < self._limit)

    # Quarantine

    def _separate(self, found: Sequence[ExtractedRecord]) -> tuple[list[ExtractedRecord],
                                                                   list[ExtractedRecord]]:
        """Split off the records whose patient has no token. Deletes have no row to protect."""
        column = self._config.patient_key
        if column is None or self._config.holds_patients:
            return list(found), []
        # An empty reference names no patient, so it is left to the column rules (F-05).
        patients = {record.row[column] for record in found
                    if record.row is not None and record.row[column] is not None}
        known = set(_guarded("TOKEN_LOOKUP_FAILED", self._table,
                             lambda: self._services.tokens.existing(patients))
                    ) if patients else set()
        records, held = [], []
        for record in found:
            missing = record.row is not None and record.row[column] in patients - known
            (held if missing else records).append(record)
        return records, held

    def _save_quarantine(self, records: Sequence[ExtractedRecord],
                         held: Sequence[ExtractedRecord]) -> None:
        """Runs after the commit and before progress is saved, so that no record is lost."""
        changed = []
        for record in held:
            # A record already held keeps its original details.
            if self._identity(record.record_key) not in self._quarantine:
                changed.append(QuarantineRecord(
                    self._table, record.record_key, record.change_version,
                    record.source_operation, record.is_deleted, self._services.now(),
                    self._services.run.execution_id))
        for record in records:
            earlier = self._quarantine.get(self._identity(record.record_key))
            if earlier:
                changed.append(replace(earlier, status="RESOLVED"))
        self._update_quarantine(changed)

    def _update_quarantine(self, changed: Sequence[QuarantineRecord]) -> None:
        if not changed:
            return
        self._state(lambda: self._services.state.save_quarantine(changed))
        for record in changed:
            self._quarantine[self._identity(record.key)] = record
            if record.status == "RESOLVED":
                del self._quarantine[self._identity(record.key)]

    def _retry_quarantined(self) -> bool:
        run, now = self._services.run.execution_id, self._services.now()
        wait = timedelta(minutes=self._token_retry.retry_after_minutes)
        # The run differs, so patients have been synchronised since the last attempt.
        due = [record for record in self._quarantine.values()
               if record.status == "OPEN" and record.last_execution_id != run
               and now - (record.last_retry_at or record.first_failed_at) >= wait]
        for first in range(0, len(due), self._limit):
            if not self._services.window_open():
                return False
            batch = due[first:first + self._limit]
            records, held = self._attempt(lambda: self._retry_unit(batch))
            self.token_retries += len(batch)
            still_held = {self._identity(record.record_key) for record in held}
            changed = []
            for record in batch:
                attempt = replace(record, last_execution_id=run, last_retry_at=now,
                                  retry_count=record.retry_count + 1)
                if self._identity(record.key) not in still_held:
                    attempt = replace(attempt, status="RESOLVED")
                elif attempt.retry_count >= self._token_retry.max_attempts:
                    attempt = replace(attempt, status="LIMIT_EXCEEDED")
                    self.limit_exceeded = True
                changed.append(attempt)
            self._update_quarantine(changed)
        return True

    def _retry_unit(self, batch: Sequence[QuarantineRecord]) -> tuple[list[ExtractedRecord],
                                                                      list[ExtractedRecord]]:
        """Read the current rows, and keep the original change version and operation."""
        with self._connector.snapshot(self._max_seconds) as snapshot:
            rows = [snapshot.row(self._table, record.key) for record in batch]
        found = [self._record("DELETE" if row is None else record.source_operation,
                              record.change_version, record.key, row)
                 for record, row in zip(batch, rows)]
        records, held = self._separate(found)
        self._write(records)
        return records, held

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
    counts = Counter(record.source_operation for record in records if record.source_operation)
    counts["records"] = len(records)
    counts["logical"] = sum(record.is_deleted is True for record in records)
    return counts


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
