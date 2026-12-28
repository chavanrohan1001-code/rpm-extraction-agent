"""Contracts between the pipeline and replaceable parts. Core code depends only on these.

Row values and keys are left out of every repr, so that they cannot reach a log by accident.
"""
from collections.abc import Collection, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal, Protocol

Row = dict[str, Any]
Position = dict[str, Any]          # opaque; only the connector reads it


@dataclass(frozen=True)
class Column:
    type: str | None               # general type, the same for every engine; None if unsupported
    native_type: str               # the engine's own full type; only the connector interprets it
    nullable: bool | None          # None if the connector cannot tell


@dataclass(frozen=True)
class TableSchema:
    columns: dict[str, Column]     # by column name, in table order
    key: tuple[str, ...]           # key columns in key order; empty if there is no key


class Reason(StrEnum):
    """Why a record was rejected (F-05). The YAML decides which one applies first."""
    EHR_MISSING = "EHR_MISSING"
    EHR_FORMAT = "EHR_FORMAT"
    EHR_DUPLICATE = "EHR_DUPLICATE"
    IDENTITY_CONFLICT = "IDENTITY_CONFLICT"
    PATIENT_HELD = "PATIENT_HELD"
    TOKEN_MISSING = "TOKEN_MISSING"
    SEVERITY_RANGE = "SEVERITY_RANGE"
    TIMEZONE_MISSING = "TIMEZONE_MISSING"
    REFERENCE_NOT_FOUND = "REFERENCE_NOT_FOUND"
    VALIDATION_FAILED = "VALIDATION_FAILED"
    LEAK_SCAN_HIT = "LEAK_SCAN_HIT"            # given by F-08


# Source (F-02, F-04)

@dataclass(frozen=True)
class Change:
    operation: str                 # "I", "U" or "D"
    version: int                   # when the key last changed; for metadata and ordering
    key: Row = field(repr=False)
    row: Row | None = field(repr=False)     # None for deletes


@dataclass(frozen=True)
class Tracking:
    position: Position             # where the source is now
    version: int                   # the same as a number, for metadata
    oldest_version: int            # changes after an older version are no longer complete


class Snapshot(Protocol):
    """One consistent view of the source. Pages hold at most `limit` items, in key order.

    Nothing is retried inside a snapshot. After an error, open a new one and repeat the unit.
    """
    def tracking(self, table: str) -> Tracking: ...
    def require_valid(self, table: str, position: Position) -> None: ...
    def rows(self, table: str, after_key: Row | None, limit: int) -> list[Row]: ...
    def changes(self, table: str, position: Position, after_key: Row | None,
                limit: int) -> list[Change]: ...
    def row(self, table: str, key: Row) -> Row | None: ...


class Connector(Protocol):
    def describe_schema(self) -> dict[str, TableSchema]: ...    # includes unconfigured tables
    def version_of(self, position: Position) -> int: ...
    def snapshot(self, max_seconds: float) -> AbstractContextManager[Snapshot]: ...


# Output (F-09)

@dataclass(frozen=True)
class ExtractedRecord:
    """A source row with its metadata. The row is plaintext: keep it in memory only.

    The identity is table, key and change version. For a key, the highest version is current.
    A deletion record has no row, `is_deleted` true and an operation other than DELETE. It says
    that a rejected version was logically deleted, so earlier versions are no longer active.
    """
    table_name: str
    record_key: Row = field(repr=False)
    source_operation: Literal["INSERT", "UPDATE", "DELETE"] | None    # None: not from a change
    change_version: int | None                                        # None: full extraction
    is_deleted: bool | None        # the source's flag; None for a physical delete
    extracted_at: datetime
    execution_id: str
    config_version: str
    row: Row | None = field(repr=False)

    @property
    def is_deletion_record(self) -> bool:
        return self.row is None and self.source_operation != "DELETE"


@dataclass(frozen=True)
class Unit:
    """Work that is committed or discarded as a whole. Every attempt has a new ID."""
    unit_id: str
    table: str
    execution_id: str


class Output(Protocol):
    """Staged work whose process stopped is never committed; the output must clear it up."""
    def stage(self, unit: Unit, records: Sequence[ExtractedRecord]) -> None: ...
    def validate(self, unit: Unit, record_count: int) -> None: ...    # raises if incomplete
    def commit(self, unit: Unit) -> None: ...      # a repeated identity replaces the earlier one
    def publish(self, unit: Unit) -> None: ...     # replaces the whole table in one step
    def discard(self, unit: Unit) -> None: ...


# State (F-11)

@dataclass(frozen=True)
class Pass:
    """An unfinished pass. Its target becomes the checkpoint when every unit is committed."""
    kind: Literal["initial", "changes"]
    start: Position
    target: Position | None                        # None until the first unit
    after_key: Row | None = field(default=None, repr=False)     # last committed key


@dataclass(frozen=True)
class TableState:
    checkpoint: Position | None                    # None until the initial load is committed
    unfinished: Pass | None = None


@dataclass(frozen=True)
class QuarantineRecord:
    """The latest rejected version of a key. Keys and metadata only, never row values or EHR-IDs.

    An open record of the patient table is also the hold on that patient.
    """
    source_id: str
    table: str
    key: Row = field(repr=False)
    patient_id: Any = field(repr=False)            # None if the row names no usable patient
    reason: Reason
    change_version: int | None                     # None: full extraction
    source_operation: str | None
    is_deleted: bool | None
    first_failed_at: datetime
    last_validated_at: datetime
    last_execution_id: str                         # the run that last tried it
    config_version: str
    config_sha256: str
    last_retry_at: datetime | None = None
    retry_count: int = 0                           # with the reason TOKEN_MISSING only
    review_due: bool = False                       # open for longer than review_after_days
    status: Literal["OPEN", "LIMIT_EXCEEDED", "RESOLVED"] = "OPEN"


@dataclass(frozen=True)
class ValidationAttempt:
    """One entry in the history of a quarantined key. Entries are only ever added."""
    source_id: str
    table: str
    key: Row = field(repr=False)
    change_version: int | None
    outcome: str                                   # a Reason, "ACCEPTED" or "DELETED"
    validated_at: datetime
    execution_id: str
    config_version: str


@dataclass(frozen=True)
class ExtractionAudit:
    execution_id: str
    config_version: str
    table: str
    mode: str
    status: str
    error_code: str | None
    checkpoint_moved: bool
    starting_version: int | None
    ending_version: int | None
    records: int                                   # without deletion records
    inserts: int
    updates: int
    physical_deletes: int
    logical_deletes: int
    quarantined: int                               # rejected versions, without retries
    quarantined_by_reason: Mapping[str, int]
    released: int                                  # open records that were accepted
    deletion_records: int
    started_at: datetime
    ended_at: datetime


class StateStore(Protocol):
    def load(self, table: str) -> TableState | None:
        """None means never extracted, which starts an initial load. Raise if unreadable."""
    def save(self, table: str, expected: TableState | None, new: TableState) -> None:
        """Replace `expected`, or raise ExtractionError CHECKPOINT_CONFLICT if it has changed."""
    def lease(self, table: str, owner: str) -> AbstractContextManager[None]:
        """Give one owner the table, or raise ExtractionError CHECKPOINT_CONFLICT."""
    def quarantine(self, table: str) -> Iterable[QuarantineRecord]:
        """Every record that is not RESOLVED."""
    def save_quarantine(self, records: Sequence[QuarantineRecord],
                        attempts: Sequence[ValidationAttempt]) -> None:
        """Add or replace records, by table and key, and add to the history, in one step."""
    def held_patients(self, table: str, patient_ids: Collection[Any]) -> Collection[Any]:
        """Those with a record in the patient table's quarantine that is not RESOLVED."""
    def replace_accepted(self, table: str, keys: Collection[Any]) -> None:
        """Start or replace the set of accepted keys of a table that others reference."""
    def update_accepted(self, table: str, added: Collection[Any],
                        removed: Collection[Any]) -> None:
        """Change the set in one step. Do nothing if no set was started: it would be partial."""
    def accepted(self, table: str, keys: Collection[Any]) -> Collection[Any]:
        """Those that are in the set. Raise if no set was started."""
    def record_audit(self, audit: ExtractionAudit) -> None: ...


# Tokens and keys (F-06, F-07)

class PatientTokens(Protocol):
    def ready(self, execution_id: str) -> bool: ...    # this run's patients have saved tokens
    def existing(self, patient_ids: Collection[Any]) -> Collection[Any]: ...


class IdentityRegistry(Protocol):
    """Which patient owns each EHR-ID. Stores a keyed hash, and keeps the key to itself (F-05).

    Both methods take EHR-IDs by patient ID and return only the patients that conflict:
    EHR_DUPLICATE if another patient owns the EHR-ID, otherwise IDENTITY_CONFLICT if this
    patient already has a different one. An owner is never changed or removed.
    """
    def check(self, ehr_ids: Mapping[Any, str]) -> Mapping[Any, Reason]: ...
    def register(self, ehr_ids: Mapping[Any, str]) -> Mapping[Any, Reason]:
        """Register those without a conflict, in the order given. Atomic, and safe to repeat."""


class Tokeniser(Protocol):
    def token_for(self, organisation_id: str, ehr_id: str) -> str: ...


class KeyWrapper(Protocol):        # deliberately has no unwrap
    key_id: str
    key_version: str
    def wrap(self, data_key: bytes) -> bytes: ...
