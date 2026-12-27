"""Contracts between the pipeline and replaceable parts. Core code depends only on these.

Row values and keys are left out of every repr, so that they cannot reach a log by accident.
"""
from collections.abc import Collection, Iterable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import datetime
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
    """Holds keys and metadata only: never the EHR-ID or row values."""
    table: str
    key: Row = field(repr=False)
    change_version: int | None
    source_operation: str | None
    is_deleted: bool | None
    first_failed_at: datetime
    last_execution_id: str                         # the run that last tried it
    last_retry_at: datetime | None = None
    retry_count: int = 0
    status: Literal["OPEN", "LIMIT_EXCEEDED", "RESOLVED"] = "OPEN"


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
    records: int
    inserts: int
    updates: int
    physical_deletes: int
    logical_deletes: int
    quarantined: int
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
    def save_quarantine(self, records: Sequence[QuarantineRecord]) -> None:
        """Add or replace, by table and key."""
    def record_audit(self, audit: ExtractionAudit) -> None: ...


# Tokens and keys (F-06, F-07)

class PatientTokens(Protocol):
    def ready(self, execution_id: str) -> bool: ...    # this run's patients have saved tokens
    def existing(self, patient_ids: Collection[Any]) -> Collection[Any]: ...


class Tokeniser(Protocol):
    def token_for(self, organisation_id: str, ehr_id: str) -> str: ...


class KeyWrapper(Protocol):        # deliberately has no unwrap
    key_id: str
    key_version: str
    def wrap(self, data_key: bytes) -> bytes: ...
