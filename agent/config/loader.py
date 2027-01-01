"""F-01: load and validate source.yaml and classification.yaml (pydantic).

Built so far: what F-03 to F-06 need. A rule that could not be applied is refused here,
so that agent/core/validate.py never has to skip one.
"""
import hashlib
import re
from dataclasses import dataclass
from datetime import time
from graphlib import CycleError, TopologicalSorter
from pathlib import Path, PureWindowsPath
from types import MappingProxyType
from typing import Annotated, Any, Literal, Mapping, TypeVar
from zoneinfo import ZoneInfo

import yaml
from pydantic import (AfterValidator, BaseModel, ConfigDict, Field, StrictBool, StrictFloat,
                      StrictInt, ValidationError, model_validator)

from agent.config.hosts import is_localhost
from agent.core.errors import ConfigError
from agent.core.interfaces import Reason

# The general column types. Each connector maps its own types onto these.
_COLUMN_TYPE = re.compile(
    r"boolean|tinyint|short|integer|long|float|double|date|rowversion"
    r"|decimal\([1-9]\d*,\d+\)"
    r"|(unicode_)?string\((max|[1-9]\d*)\)"
    r"|fixed_(unicode_)?string\([1-9]\d*\)"
    r"|(time|datetime|datetime_offset)\(\d\)")
_TEXT_TYPE = re.compile(r"(fixed_)?(unicode_)?string\(.+\)")
_NUMERIC_TYPE = re.compile(r"tinyint|short|integer|long|float|double|decimal\(.+\)")
_DATETIME_TYPE = re.compile(r"datetime(_offset)?\(.+\)")
# The other reasons are set by the kind of check, and decide when a record is tried again.
_RULE_REASONS = {Reason.EHR_MISSING, Reason.EHR_FORMAT, Reason.SEVERITY_RANGE,
                 Reason.TIMEZONE_MISSING, Reason.VALIDATION_FAILED}


def _column_type(value: str) -> str:
    if not _COLUMN_TYPE.fullmatch(value):
        raise ValueError("not a general column type")
    return value


def _regex(value: str) -> str:
    try:
        re.compile(value, re.ASCII)
    except re.error:
        raise ValueError("not a regular expression") from None
    return value


def _rule_reason(value: Reason) -> Reason:
    if value not in _RULE_REASONS:
        raise ValueError("not a reason that a rule can give")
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
    references: Name | None = None     # the table whose key this column holds
    reasons: Annotated[
        dict[Literal["required", "regex", "range"],
             Annotated[Reason, AfterValidator(_rule_reason)]],
        AfterValidator(MappingProxyType)] = Field(default_factory=lambda: MappingProxyType({}))

    @model_validator(mode="after")
    def _rules_are_usable(self) -> "RulesConfig":
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("min is above max")
        used = {"required": self.required, "regex": self.regex is not None,
                "range": self.min is not None or self.max is not None}
        if any(not used[rule] for rule in self.reasons):
            raise ValueError("a reason is given for a rule that is not set")
        return self


class ColumnConfig(_Model):
    data_class: Literal["reference", "technical", "operational", "clinical", "linkable",
                        "staff_pii", "direct_pii", "free_text"] = Field(alias="class")
    action: Literal["keep", "technical", "drop", "encrypt", "tokenise", "patient_key"]
    type: Annotated[str, AfterValidator(_column_type)]
    nullable: StrictBool
    rules: RulesConfig = Field(default_factory=RulesConfig)

    @model_validator(mode="after")
    def _rules_fit_the_column(self) -> "ColumnConfig":
        rules = self.rules
        if rules.regex is not None and not _TEXT_TYPE.fullmatch(self.type):
            raise ValueError("regex needs a text column")
        if ((rules.min is not None or rules.max is not None)
                and not _NUMERIC_TYPE.fullmatch(self.type)):
            raise ValueError("min and max need a numeric column")
        if self.action == "tokenise" and not (rules.required and rules.unique):
            raise ValueError("a tokenise column must be required and unique")
        if rules.unique and self.action != "tokenise":
            raise ValueError("unique is supported only on the tokenise column")
        return self


class TableConfig(_Model):
    mode: Literal["full", "change_tracking"]
    key: Annotated[Names, Field(min_length=1)]
    depends_on: Names
    event_time: Name | None = None     # orders released records; nothing else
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
        if self.holds_patients and self.key != (self.patient_key,):
            raise ValueError("the key of the patient table must be its patient_key column")
        return self

    @model_validator(mode="after")
    def _event_time_is_a_time(self) -> "TableConfig":
        if self.event_time is not None:
            column = self.columns.get(self.event_time)
            if column is None or not _DATETIME_TYPE.fullmatch(column.type):
                raise ValueError("event_time must be a listed datetime column")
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
        return self.ehr_column is not None

    @property
    def ehr_column(self) -> str | None:
        """The column whose value is tokenised and must be unique."""
        return next(iter(self._with_action("tokenise")), None)


class ClassificationConfig(_Model):
    version: Positive
    on_unknown_column: Literal["fail_table"]
    logical_delete_column: Name
    reason_order: tuple[Reason, ...]   # the first one that applies is the record's reason
    tables: Table[TableConfig]

    @model_validator(mode="after")
    def _reason_order_is_complete(self) -> "ClassificationConfig":
        if len(self.reason_order) != len(Reason) or set(self.reason_order) != set(Reason):
            raise ValueError("reason_order must list every reason once")
        return self

    @model_validator(mode="after")
    def _references_can_be_checked(self) -> "ClassificationConfig":
        for name, table in self.tables.items():
            for column_name, column in table.columns.items():
                parent = column.rules.references
                if parent is None:
                    continue
                if parent not in self.tables or parent not in table.depends_on:
                    raise ValueError(f"{name}.{column_name}: must depend on the table it "
                                     "references")
                key = self.tables[parent].key
                if len(key) != 1:
                    raise ValueError(f"{name}.{column_name}: references a composite key")
                if self.tables[parent].columns[key[0]].type != column.type:
                    raise ValueError(f"{name}.{column_name}: its type differs from the key it "
                                     "references")
        return self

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

    @property
    def patient_table(self) -> str | None:
        return next((name for name, table in self.tables.items() if table.holds_patients), None)

    @property
    def referenced_tables(self) -> frozenset[str]:
        """The tables whose accepted keys must be recorded."""
        return frozenset(column.rules.references for table in self.tables.values()
                         for column in table.columns.values() if column.rules.references)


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


class QuarantineConfig(_Model):
    review_after_days: Positive


Seconds = Annotated[StrictInt | StrictFloat, Field(gt=0, allow_inf_nan=False)]


class RequestRetryConfig(_Model):
    """For one request to the tokenisation service. TokenRetryConfig is for quarantined rows."""
    max_attempts: Positive
    initial_delay_seconds: Seconds
    max_delay_seconds: Seconds
    backoff_multiplier: Annotated[StrictInt | StrictFloat, Field(ge=1, allow_inf_nan=False)]
    jitter: Annotated[StrictInt | StrictFloat, Field(ge=0, lt=1)]      # a share of each delay


class TokenisationConfig(_Model):
    implementation: Literal["stand_in", "service"]
    mapping_file: Name | None = None   # stand_in only
    token_pattern: Name
    request_timeout_seconds: Seconds
    max_parallel_requests: Positive
    retry: RequestRetryConfig


class SourceConfig(_Model):
    environment: Literal["development", "production"]
    source_id: Name
    organisation_id: Name
    connector: Literal["sqlserver"]
    connection: ConnectionConfig
    extraction: ExtractionConfig
    quarantine: QuarantineConfig
    tokenisation: TokenisationConfig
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
    _check_tokenisation(source)
    classification, digest = _load(config_dir / "classification.yaml", ClassificationConfig)
    return Config(source, classification, _table_order(classification.tables), digest)


def _check_tokenisation(source: SourceConfig) -> None:
    """Settings that are well formed but must not be used (F-06, section 5)."""
    settings, problems = source.tokenisation, []
    if settings.implementation == "stand_in":
        if source.environment != "development" or not is_localhost(source.connection.server):
            raise ConfigError("TOKEN_STANDIN_PRODUCTION_BLOCKED", [
                "source.yaml: tokenisation.implementation: the stand-in needs the development "
                "environment and a localhost source"])
        if settings.mapping_file is None or not _is_private_path(settings.mapping_file):
            problems.append("mapping_file: must be in a folder of its own under state/")
    else:
        problems.append("implementation: the client for the service is not built yet")
        if settings.mapping_file is not None:
            problems.append("mapping_file: only the stand-in has one")
    try:
        re.compile(settings.token_pattern, re.ASCII)
    except re.error:
        problems.append("token_pattern: not a regular expression")
    if settings.retry.initial_delay_seconds > settings.retry.max_delay_seconds:
        problems.append("retry: initial_delay_seconds is above max_delay_seconds")
    if problems:
        raise ConfigError("TOKEN_CONFIG_INVALID",
                          [f"source.yaml: tokenisation.{problem}" for problem in problems])


def _is_private_path(value: str) -> bool:
    path = PureWindowsPath(value)      # understands both kinds of separator
    return (not path.anchor and ".." not in path.parts and len(path.parts) > 2
            and path.parts[0] == "state")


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
