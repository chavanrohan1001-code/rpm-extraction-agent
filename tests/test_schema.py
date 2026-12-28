import json
from dataclasses import replace

import pytest

from agent.config.loader import ClassificationConfig, Config, _table_order
from agent.core.errors import ConnectorError
from agent.core.interfaces import Column, Reason, TableSchema
from agent.core.schema import (RunContext, SchemaReadError, Status, check_schema, recheck_schema)

PASSED, FAILED, BLOCKED = Status.PASSED, Status.FAILED, Status.BLOCKED
# observation -> assignment -> patient; provider is independent
DEPENDS_ON = {"observation": ["assignment"], "assignment": ["patient"], "patient": [],
              "provider": []}
GOOD = TableSchema({"site": Column("string(5)", "varchar(5)", False),
                    "no": Column("integer", "int", False),
                    "rate": Column("decimal(10,2)", "decimal(10,2)", True),
                    "isDeleted": Column("boolean", "bit", False)}, ("site", "no"))


class Source:
    """Stands in for any connector: core sees only the protocol."""

    def __init__(self):
        self.tables = {name: GOOD for name in DEPENDS_ON}
        self.error = None

    def describe_schema(self):
        if self.error:
            raise self.error
        return dict(self.tables)

    def change(self, table, column, **values):
        columns = dict(self.tables[table].columns)
        columns[column] = replace(columns[column], **values)
        self.tables[table] = replace(self.tables[table], columns=columns)


@pytest.fixture
def source():
    return Source()


@pytest.fixture(scope="module")
def config():
    columns = {name: {"type": c.type, "nullable": c.nullable, "class": "operational",
                      "action": "keep"} for name, c in GOOD.columns.items()}
    classification = ClassificationConfig.model_validate({
        "version": 7, "on_unknown_column": "fail_table", "logical_delete_column": "isDeleted",
        "reason_order": list(Reason),
        "tables": {name: {"mode": "full", "key": GOOD.key, "depends_on": depends_on,
                          "columns": columns} for name, depends_on in DEPENDS_ON.items()}})
    return Config(None, classification, _table_order(classification.tables), "abc")


@pytest.fixture
def run(config):
    return RunContext.start(config)


@pytest.fixture
def check(source, config, run):
    return lambda: check_schema(source, config, run)


def found(report):
    """Alerts other than the ones for blocked tables."""
    return [(a.alert_code, a.table_name, a.column_name) for a in report.alerts
            if a.alert_code != "DEPENDENCY_FAILED"]


def test_matching_schema_passes(check):
    report = check()
    assert set(report.tables.values()) == {PASSED}
    assert report.alerts == ()


def test_column_order_is_ignored(source, check):
    reordered = dict(reversed(GOOD.columns.items()))
    source.tables["provider"] = replace(GOOD, columns=reordered)
    assert check().alerts == ()


def test_renamed_column_is_one_unlisted_and_one_missing(source, check):
    columns = {"Rate" if name == "rate" else name: c for name, c in GOOD.columns.items()}
    source.tables["provider"] = replace(GOOD, columns=columns)      # differs only in case
    report = check()
    assert report.tables["provider"] is FAILED
    assert found(report) == [("UNLISTED_COLUMN", "provider", "Rate"),
                             ("MISSING_COLUMN", "provider", "rate")]


@pytest.mark.parametrize("column, change, code, expected, actual", [
    ("no", {"type": "long"}, "TYPE_MISMATCH", "integer", "long"),
    ("site", {"type": "string(6)"}, "TYPE_MISMATCH", "string(5)", "string(6)"),
    ("rate", {"type": "decimal(18,4)"}, "TYPE_MISMATCH", "decimal(10,2)", "decimal(18,4)"),
    ("rate", {"type": None, "native_type": "money"}, "TYPE_METADATA_UNSUPPORTED",
     "decimal(10,2)", "money"),
])
def test_type_difference_fails(source, check, column, change, code, expected, actual):
    source.change("provider", column, **change)
    report = check()
    assert report.tables["provider"] is FAILED
    assert found(report) == [(code, "provider", column)]
    assert (report.alerts[0].expected_type, report.alerts[0].actual_type) == (expected, actual)


@pytest.mark.parametrize("column, actual, code", [
    ("no", True, "NULLABILITY_MISMATCH"),
    ("rate", False, "NULLABILITY_MISMATCH"),
    ("no", None, "NULLABILITY_METADATA_UNAVAILABLE"),
    ("rate", None, "NULLABILITY_METADATA_UNAVAILABLE"),
])
def test_nullability_difference_fails(source, check, column, actual, code):
    source.change("provider", column, nullable=actual)
    report = check()
    assert report.tables["provider"] is FAILED
    assert found(report) == [(code, "provider", column)]


@pytest.mark.parametrize("key", [(), ("site",), ("no", "site"), ("site", "no", "rate")])
def test_key_difference_fails(source, check, key):
    source.tables["provider"] = replace(GOOD, key=key)
    report = check()
    assert report.tables["provider"] is FAILED
    assert found(report) == [("KEY_CHANGED", "provider", None)]
    alert = report.alerts[0].to_dict()
    assert (alert["expected_key"], alert["actual_key"]) == (["site", "no"], list(key))


def test_all_differences_are_reported(source, check):
    source.change("provider", "no", type="long", nullable=True)
    source.tables["patient"] = replace(GOOD, key=())
    assert found(check()) == [("KEY_CHANGED", "patient", None),
                              ("TYPE_MISMATCH", "provider", "no"),
                              ("NULLABILITY_MISMATCH", "provider", "no")]


def test_renamed_table_is_missing_and_unlisted(source, check):
    source.tables["supplier"] = source.tables.pop("provider")
    report = check()
    assert found(report) == [("UNLISTED_TABLE", "supplier", None),
                             ("TABLE_NOT_FOUND", "provider", None)]
    assert "supplier" not in report.tables


def test_unlisted_table_alone_stops_nothing(source, check):
    source.tables["extra"] = GOOD
    report = check()
    assert set(report.tables.values()) == {PASSED}
    assert [(a.alert_code, a.severity) for a in report.alerts] == [("UNLISTED_TABLE", "MEDIUM")]


# Dependencies

def test_direct_and_indirect_dependents_are_blocked(source, check):
    del source.tables["patient"]
    report = check()
    assert report.tables == {"patient": FAILED, "assignment": BLOCKED, "observation": BLOCKED,
                             "provider": PASSED}
    blocked = {a.table_name: a.failed_dependencies for a in report.alerts
               if a.alert_code == "DEPENDENCY_FAILED"}
    assert blocked == {"assignment": ("patient",), "observation": ("patient",)}


def test_failed_dependent_keeps_its_own_failure(source, check):
    del source.tables["patient"], source.tables["assignment"]
    report = check()
    assert report.tables["assignment"] is FAILED
    assert report.alerts[-1].failed_dependencies == ("assignment", "patient")


# Reading the schema

def test_unreadable_schema_stops_the_run(source, check):
    source.error = ConnectorError("AUTH_FAILED")
    with pytest.raises(SchemaReadError) as caught:
        check()
    alert = caught.value.alert
    assert (alert.alert_code, alert.connector_code) == ("SOURCE_SCHEMA_READ_FAILED",
                                                        "AUTH_FAILED")


# Second check, before output is committed

def test_recheck_passes_when_nothing_changed(source, config, run, check):
    report = check()
    assert recheck_schema(source, config, report, ["patient", "provider"], run) == report


@pytest.mark.parametrize("change", [
    lambda s: s.change("patient", "no", type="long"),
    lambda s: s.change("patient", "no", nullable=True),
    lambda s: s.change("patient", "no", native_type="other"),
    lambda s: s.tables.update(patient=replace(GOOD, key=("no", "site"))),
    lambda s: s.tables.update(patient=TableSchema({}, ())),
    lambda s: s.tables.pop("patient"),
])
def test_change_during_the_run_fails_table_and_dependents(source, config, run, check, change):
    report = check()
    change(source)
    after = recheck_schema(source, config, report, ["patient"], run)
    assert after.tables == {"patient": FAILED, "assignment": BLOCKED, "observation": BLOCKED,
                            "provider": PASSED}
    assert found(after) == [("SCHEMA_CHANGED_DURING_RUN", "patient", None)]
    assert set(report.tables.values()) == {PASSED}


def test_recheck_looks_only_at_the_given_tables(source, config, run, check):
    report = check()
    source.change("provider", "no", type="long")
    assert recheck_schema(source, config, report, ["patient"], run) == report


def test_recheck_never_clears_an_earlier_failure(source, config, run, check):
    source.change("patient", "no", type="long")
    report = check()
    source.change("patient", "no", type="integer")
    after = recheck_schema(source, config, report, ["patient", "assignment", "provider"], run)
    assert after == report


def test_failed_reread_fails_the_waiting_tables(source, config, run, check):
    report = check()
    source.error = ConnectorError("CONNECTION_FAILED")
    after = recheck_schema(source, config, report, ["provider"], run)
    assert after.tables["provider"] is FAILED and after.tables["patient"] is PASSED
    assert found(after) == [("SOURCE_SCHEMA_READ_FAILED", "provider", None)]
    assert after.alerts[0].connector_code == "CONNECTION_FAILED"


# Alerts

def test_alert_contents(source, run, check):
    source.change("provider", "no", type="long")
    alert = json.loads(json.dumps(check().alerts[0].to_dict()))
    assert alert.pop("message") and alert.pop("action_required")
    assert alert == {"alert_code": "TYPE_MISMATCH", "severity": "HIGH", "table_name": "provider",
                     "column_name": "no", "expected_type": "integer", "actual_type": "long",
                     "execution_id": run.execution_id, "config_version": "7"}


def test_run_records_the_configuration(config, run):
    assert (run.config_version, run.config_sha256) == ("7", "abc")
    assert run.started_at.tzinfo is not None
    assert RunContext.start(config).execution_id != run.execution_id
