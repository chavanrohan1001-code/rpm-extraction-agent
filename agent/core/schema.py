"""F-03: compare source schema with classification; fail the table on differences.

Works on schema metadata only, so alerts cannot contain row values.
"""
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, fields
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any

from agent.config.loader import Config, TableConfig
from agent.core.errors import ConnectorError
from agent.core.interfaces import Connector, TableSchema

_REVIEW = "Review the source schema and submit an approved YAML change."
# code: (message, action required)
_TEXT = {
    "SOURCE_SCHEMA_READ_FAILED": (
        "The source schema could not be read.",
        "Check the source connection and the account's permissions."),
    "UNLISTED_TABLE": (
        "The source has a table that is not in the approved YAML. It is not extracted.", _REVIEW),
    "TABLE_NOT_FOUND": ("A configured table was not found in the source.", _REVIEW),
    "UNLISTED_COLUMN": ("The source has a column that is not in the approved YAML.", _REVIEW),
    "MISSING_COLUMN": ("A column in the approved YAML was not found in the source.", _REVIEW),
    "TYPE_MISMATCH": (
        "Source column data type does not match the approved YAML schema.", _REVIEW),
    "TYPE_METADATA_UNSUPPORTED": (
        "The connector has no general type for this source column.",
        "Add a type mapping to the connector, or change the source column."),
    "NULLABILITY_MISMATCH": (
        "Source column nullability does not match the approved YAML schema.", _REVIEW),
    "NULLABILITY_METADATA_UNAVAILABLE": (
        "The connector could not tell whether this column allows nulls.",
        "Check the connector and the account's permission to read metadata."),
    "KEY_CHANGED": ("The primary key does not match the approved YAML schema.", _REVIEW),
    "DEPENDENCY_FAILED": (
        "The table is blocked because a table it depends on failed.",
        "Resolve the failed table first."),
    "SCHEMA_CHANGED_DURING_RUN": (
        "The source schema changed after it was checked.",
        "Discard this table's output, review the source schema and run again."),
}


class Status(StrEnum):
    PASSED = "PASSED"
    FAILED = "FAILED"
    BLOCKED = "BLOCKED"


@dataclass(frozen=True)
class RunContext:
    execution_id: str
    config_version: str
    config_sha256: str
    started_at: datetime

    @classmethod
    def start(cls, config: Config) -> "RunContext":
        return cls(str(uuid.uuid4()), str(config.classification.version),
                   config.classification_sha256, datetime.now(timezone.utc))


@dataclass(frozen=True)
class Alert:
    alert_code: str
    severity: str
    message: str
    execution_id: str
    config_version: str
    action_required: str
    table_name: str | None = None
    column_name: str | None = None
    expected_type: str | None = None
    actual_type: str | None = None
    expected_nullable: bool | None = None
    actual_nullable: bool | None = None
    expected_key: tuple[str, ...] | None = None
    actual_key: tuple[str, ...] | None = None
    failed_dependencies: tuple[str, ...] | None = None
    connector_code: str | None = None
    change_version: int | None = None       # from here on, extraction failures only (F-04)
    retry_count: int | None = None
    recovery_status: str | None = None
    raised_at: str | None = None
    counts: Mapping[str, int] | None = None     # quarantined records only (F-05)

    def to_dict(self) -> dict[str, Any]:
        """Fields that do not apply are left out."""
        values = {field.name: getattr(self, field.name) for field in fields(self)}
        return {name: list(value) if isinstance(value, tuple)
                else dict(value) if isinstance(value, Mapping) else value
                for name, value in values.items() if value is not None}


@dataclass(frozen=True)
class SchemaReport:
    tables: Mapping[str, Status]            # every configured table
    alerts: tuple[Alert, ...]
    captured: Mapping[str, TableSchema]     # as first read, for recheck_schema


class SchemaReadError(Exception):
    """The schema could not be read, so no table can be checked."""

    def __init__(self, alert: Alert) -> None:
        self.alert = alert
        super().__init__(f"{alert.alert_code} {alert.connector_code}")


def check_schema(connector: Connector, config: Config, run: RunContext) -> SchemaReport:
    """Compare every configured table with the source. Extract only tables that PASSED."""
    failure = None
    try:
        captured = connector.describe_schema()
    except ConnectorError as error:
        failure = error.code
    if failure:
        raise SchemaReadError(_alert(run, "SOURCE_SCHEMA_READ_FAILED", connector_code=failure))

    tables = config.classification.tables
    alerts = [_alert(run, "UNLISTED_TABLE", table) for table in captured if table not in tables]
    failed = set()
    for name, expected in tables.items():
        differences = _differences(run, name, expected, captured.get(name))
        if differences:
            failed.add(name)
            alerts += differences
    return _report(config, run, failed, alerts, captured)


def recheck_schema(connector: Connector, config: Config, report: SchemaReport,
                   tables: Iterable[str], run: RunContext) -> SchemaReport:
    """Read the schema again before the output of `tables` is committed.

    Commit a table only if it is still PASSED in the returned report. This detects a change;
    it does not guarantee that the rows came from one consistent snapshot.
    """
    waiting = [table for table in tables if report.tables[table] is Status.PASSED]
    code, connector_code, current = "SCHEMA_CHANGED_DURING_RUN", None, {}
    try:
        current = connector.describe_schema()
    except ConnectorError as error:
        code, connector_code = "SOURCE_SCHEMA_READ_FAILED", error.code
    changed = [table for table in waiting
               if connector_code or current.get(table) != report.captured[table]]
    failed = {table for table, status in report.tables.items() if status is Status.FAILED}
    # _report works out again which tables are blocked.
    alerts = [alert for alert in report.alerts if alert.alert_code != "DEPENDENCY_FAILED"]
    alerts += [_alert(run, code, table, connector_code=connector_code) for table in changed]
    return _report(config, run, failed | set(changed), alerts, report.captured)


def _differences(run: RunContext, table: str, expected: TableConfig,
                 actual: TableSchema | None) -> list[Alert]:
    if actual is None:
        return [_alert(run, "TABLE_NOT_FOUND", table)]
    alerts = [_alert(run, "UNLISTED_COLUMN", table, column)
              for column in actual.columns if column not in expected.columns]
    for name, column in expected.columns.items():
        found = actual.columns.get(name)
        if found is None:
            alerts.append(_alert(run, "MISSING_COLUMN", table, name))
            continue
        if found.type is None:
            alerts.append(_alert(run, "TYPE_METADATA_UNSUPPORTED", table, name,
                                 expected_type=column.type, actual_type=found.native_type))
        elif found.type != column.type:
            alerts.append(_alert(run, "TYPE_MISMATCH", table, name,
                                 expected_type=column.type, actual_type=found.type))
        if found.nullable is None:
            alerts.append(_alert(run, "NULLABILITY_METADATA_UNAVAILABLE", table, name,
                                 expected_nullable=column.nullable))
        elif found.nullable != column.nullable:
            alerts.append(_alert(run, "NULLABILITY_MISMATCH", table, name,
                                 expected_nullable=column.nullable,
                                 actual_nullable=found.nullable))
    if actual.key != expected.key:
        alerts.append(_alert(run, "KEY_CHANGED", table,
                             expected_key=expected.key, actual_key=actual.key))
    return alerts


def _report(config: Config, run: RunContext, failed: set[str], alerts: list[Alert],
            captured: Mapping[str, TableSchema]) -> SchemaReport:
    causes: dict[str, set[str]] = {}        # table to the failed tables that stop it
    blocked = []
    for name in config.table_order:
        depends_on = config.classification.tables[name].depends_on
        upstream = set().union(*(causes[other] for other in depends_on))
        causes[name] = upstream | {name} if name in failed else upstream
        if upstream and name not in failed:
            blocked.append(_alert(run, "DEPENDENCY_FAILED", name,
                                  failed_dependencies=tuple(sorted(upstream))))
    statuses = {name: Status.FAILED if name in failed
                else Status.BLOCKED if causes[name] else Status.PASSED
                for name in config.classification.tables}
    return SchemaReport(statuses, (*alerts, *blocked), captured)


def _alert(run: RunContext, code: str, table: str | None = None, column: str | None = None,
           **details: Any) -> Alert:
    message, action = _TEXT[code]
    return Alert(code, "MEDIUM" if code == "UNLISTED_TABLE" else "HIGH", message,
                 run.execution_id, run.config_version, action, table, column, **details)
