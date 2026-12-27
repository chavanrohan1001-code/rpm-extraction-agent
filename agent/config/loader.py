"""F-01: load and validate source.yaml and classification.yaml (pydantic).

Built so far: what F-03 and F-04 need. Column rules are checked for structure only; F-05
applies them.
"""
import hashlib
import re
from dataclasses import dataclass
from datetime import time
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Any, Literal, Mapping, TypeVar
from zoneinfo import ZoneInfo

import yaml
from pydantic import (AfterValidator, BaseModel, ConfigDict, Field, StrictBool, StrictFloat,
                      StrictInt, ValidationError, model_validator)

from agent.core.errors import ConfigError

# The general column types. Each connector maps its own types onto these.
_COLUMN_TYPE = re.compile(
    r"boolean|tinyint|short|integer|long|float|double|date|rowversion"
    r"|decimal\([1-9]\d*,\d+\)"
    r"|(unicode_)?string\((max|[1-9]\d*)\)"
    r"|fixed_(unicode_)?string\([1-9]\d*\)"
    r"|(time|datetime|datetime_offset)\(\d\)")


def _column_type(value: str) -> str:
    if not _COLUMN_TYPE.fullmatch(value):
        raise ValueError("not a general column type")
    return value


def _regex(value: str) -> str:
    try:
        re.compile(value)
    except re.error:
        raise ValueError("not a regular expression") from None
    return value


def _clock_time(value: str) -> str:
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", value):
        raise ValueError("not a time written as HH:MM")
    return value


def _time_zone(value: str) -> str:
    try:
        ZoneInfo(value)
    except (KeyError, ValueError, OSError):
        raise ValueError("not a known time zone") from None
    return value


def _distinct(names: tuple[str, ...]) -> tuple[str, ...]:
    if len(set(names)) != len(names):
        raise ValueError("names are repeated")
    return names


V = TypeVar("V")
M = TypeVar("M", bound=BaseModel)
Name = Annotated[str, Field(min_length=1)]
Names = Annotated[tuple[Name, ...], AfterValidator(_distinct)]
# Read-only, so that nothing can change the contract during a run.
Table = Annotated[dict[Name, V], Field(min_length=1), AfterValidator(MappingProxyType)]
Positive = Annotated[StrictInt, Field(ge=1)]


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class RulesConfig(_Model):
    required: StrictBool = False
    unique: StrictBool = False
    regex: Annotated[str, AfterValidator(_regex)] | None = None
    min: StrictInt | StrictFloat | None = None
    max: StrictInt | StrictFloat | None = None


class ColumnConfig(_Model):
    data_class: Literal["reference", "technical", "operational", "clinical", "linkable",
                        "staff_pii", "direct_pii", "free_text"] = Field(alias="class")
    action: Literal["keep", "technical", "drop", "encrypt", "tokenise", "patient_key"]
    type: Annotated[str, AfterValidator(_column_type)]
    nullable: StrictBool
    rules: RulesConfig = RulesConfig()


class TableConfig(_Model):
    mode: Literal["full", "change_tracking"]
    key: Annotated[Names, Field(min_length=1)]
    depends_on: Names
    columns: Table[ColumnConfig]

    @model_validator(mode="after")
    def _key_is_listed(self) -> "TableConfig":
        if not set(self.key) <= set(self.columns):
            raise ValueError("a key column is not listed")
        return self

    @model_validator(mode="after")
    def _patient_reference(self) -> "TableConfig":
        if len(self._with_action("patient_key")) > 1:
            raise ValueError("more than one patient_key column")
        return self

    def _with_action(self, action: str) -> list[str]:
        return [name for name, column in self.columns.items() if column.action == action]

    @property
    def patient_key(self) -> str | None:
        """The column that identifies a patient."""
        return next(iter(self._with_action("patient_key")), None)

    @property
    def holds_patients(self) -> bool:
        """The patient table is the one whose EHR-ID is tokenised."""
        return bool(self._with_action("tokenise"))


class ClassificationConfig(_Model):
    version: Positive
    on_unknown_column: Literal["fail_table"]
    logical_delete_column: Name
    tables: Table[TableConfig]

    @model_validator(mode="after")
    def _logical_delete_is_listed(self) -> "ClassificationConfig":
        for name, table in self.tables.items():
            column = table.columns.get(self.logical_delete_column)
            if (column is None or column.type != "boolean" or column.nullable
                    or column.action != "keep"):
                raise ValueError(f"{name}: the logical-delete column must be listed as a "
                                 "non-null boolean with action keep")
        return self

    @model_validator(mode="after")
    def _patients_come_first(self) -> "ClassificationConfig":
        references = [name for name, table in self.tables.items() if table.patient_key]
        patients = [name for name, table in self.tables.items() if table.holds_patients]
        if len(patients) > 1 or (references and not patients):
            raise ValueError("exactly one table must have a tokenise column")
        for name in references:
            table = self.tables[name]
            if table.mode != "change_tracking":
                raise ValueError(f"{name}: a table with a patient_key must use change_tracking")
            if not table.holds_patients and patients[0] not in table.depends_on:
                raise ValueError(f"{name}: must depend on {patients[0]}")
        return self


class ConnectionConfig(_Model):
    server: Name
    database: Name
    db_schema: Name = Field(alias="schema")
    driver: Name
    authentication: Literal["windows"]
    encrypt: Literal["mandatory", "strict"]
    validate_certificate: StrictBool


ClockTime = Annotated[str, AfterValidator(_clock_time)]


class WindowConfig(_Model):
    start: ClockTime
    end: ClockTime                     # earlier than start if the window crosses midnight
    timezone: Annotated[str, AfterValidator(_time_zone)]

    @model_validator(mode="after")
    def _is_not_empty(self) -> "WindowConfig":
        if self.start == self.end:
            raise ValueError("start and end are the same")
        return self

    @property
    def hours(self) -> tuple[time, time]:
        return time.fromisoformat(self.start), time.fromisoformat(self.end)


class TokenRetryConfig(_Model):
    max_attempts: Positive
    retry_after_minutes: Annotated[StrictInt, Field(ge=0)]


class ExtractionConfig(_Model):
    batch_rows: Positive
    max_parallel: Positive
    max_batch_duration_minutes: Annotated[StrictInt, Field(ge=1, le=15)]
    window: WindowConfig
    token_retry: TokenRetryConfig


class SourceConfig(_Model):
    source_id: Name
    organisation_id: Name
    connector: Literal["sqlserver"]
    connection: ConnectionConfig
    extraction: ExtractionConfig
    staging_path: Name


@dataclass(frozen=True)
class Config:
    source: SourceConfig
    classification: ClassificationConfig
    table_order: tuple[str, ...]       # every table, after the tables it depends on
    classification_sha256: str         # identifies the file; does not prove it was approved


def load_config(config_dir: Path) -> Config:
    """Read each file once. Later changes to the files do not affect the result."""
    source, _ = _load(config_dir / "source.yaml", SourceConfig)
    classification, digest = _load(config_dir / "classification.yaml", ClassificationConfig)
    return Config(source, classification, _table_order(classification.tables), digest)


class _UniqueKeyLoader(yaml.SafeLoader):
    """Refuses a repeated key. PyYAML would silently keep the last one."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        seen = set()
        for key, _ in node.value:
            if isinstance(key, yaml.ScalarNode):
                if key.value in seen:
                    raise yaml.constructor.ConstructorError(None, None, "repeated key",
                                                            key.start_mark)
                seen.add(key.value)
        return super().construct_mapping(node, deep)


def _load(path: Path, model: type[M]) -> tuple[M, str]:
    # Errors are raised outside the handlers: the originals can quote file contents.
    try:
        content = path.read_bytes()
        return (model.model_validate(yaml.load(content, _UniqueKeyLoader)),
                hashlib.sha256(content).hexdigest())
    except OSError:
        problems = ["cannot be read"]
    except yaml.YAMLError as error:
        mark = getattr(error, "problem_mark", None)
        problems = [f"line {mark.line + 1}: invalid YAML" if mark else "invalid YAML"]
    except ValidationError as error:
        problems = [f"{'.'.join(map(str, e['loc'])) or 'file'}: {_reason(e)}"
                    for e in error.errors(include_input=False, include_url=False)]
    raise ConfigError("CONFIG_INVALID", [f"{path.name}: {problem}" for problem in problems])


def _reason(error: Any) -> str:
    # Only our own messages are repeated; pydantic's can include the value.
    return str(error["ctx"]["error"]) if error["type"] == "value_error" else error["type"]


def _table_order(tables: Mapping[str, TableConfig]) -> tuple[str, ...]:
    problems = [f"{name}: depends on unlisted table {other}"
                for name, table in tables.items()
                for other in table.depends_on if other not in tables]
    if not problems:
        try:
            graph = {name: table.depends_on for name, table in tables.items()}
            return tuple(TopologicalSorter(graph).static_order())
        except CycleError as error:
            problems = [f"circular dependency: {', '.join(sorted(set(error.args[1])))}"]
    raise ConfigError("DEPENDENCY_CONFIG_INVALID", problems)
