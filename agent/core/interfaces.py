"""Contracts between the pipeline and replaceable parts. Core code depends only on these."""
from dataclasses import dataclass
from typing import Any, Iterable, Protocol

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


@dataclass(frozen=True)
class Change:
    operation: str                 # "I", "U" or "D"
    key: Row
    row: Row | None                # None for deletes


class Connector(Protocol):
    def describe_schema(self) -> dict[str, TableSchema]: ...    # includes unconfigured tables
    def current_position(self) -> Position: ...
    def full_read(self, table: str, after_key: Row | None, limit: int) -> list[Row]: ...
    def changes_since(self, table: str, position: Position) -> Iterable[Change]: ...
    def position_is_valid(self, table: str, position: Position) -> bool: ...


class Tokeniser(Protocol):
    def token_for(self, organisation_id: str, ehr_id: str) -> str: ...


class KeyWrapper(Protocol):        # deliberately has no unwrap
    key_id: str
    key_version: str
    def wrap(self, data_key: bytes) -> bytes: ...
