from pathlib import Path

import pytest
import yaml

from agent.config.loader import load_config
from agent.core.errors import ConfigError
from agent.core.interfaces import Reason

REAL = Path(__file__).parents[1] / "config"


def column(**changes):
    return {"type": "integer", "nullable": False, "class": "operational", "action": "keep",
            **changes}


DELETED = {"isDeleted": column(type="boolean")}


def table(*depends_on, columns=None, **changes):
    if columns is None:
        columns = {"id": column()}
    return {"mode": "full", "key": ["id"], "depends_on": list(depends_on),
            "columns": columns and {**columns, **DELETED}, **changes}


def patient(**changes):
    return table(mode="change_tracking", columns={
        "id": column(action="patient_key"),
        "ehr_id": column(type="string(20)", action="tokenise",
                         rules={"required": True, "unique": True})}, **changes)


def visit(*depends_on, **changes):
    return table(*depends_on, columns={"id": column(), "patient": column(action="patient_key")},
                 **{"mode": "change_tracking", **changes})


@pytest.fixture
def load(tmp_path):
    (tmp_path / "source.yaml").write_bytes((REAL / "source.yaml").read_bytes())

    def load(tables, **changes):
        content = {"version": 3, "on_unknown_column": "fail_table",
                   "logical_delete_column": "isDeleted",
                   "reason_order": [str(reason) for reason in Reason], "tables": tables, **changes}
        (tmp_path / "classification.yaml").write_text(yaml.safe_dump(content), encoding="utf-8")
        return load_config(tmp_path)
    load.dir = tmp_path
    return load


def error_from(call, *args, **kwargs):
    with pytest.raises(ConfigError) as caught:
        call(*args, **kwargs)
    return caught.value


def test_project_configuration_is_valid():
    config = load_config(REAL)
    assert len(config.table_order) == len(config.classification.tables) == 8
    assert config.source.connection.db_schema == "dbo"


@pytest.mark.parametrize("name", ["type", "nullable", "class", "action"])
def test_every_column_attribute_is_required(load, name):
    incomplete = column()
    del incomplete[name]
    error = error_from(load, {"a": table(columns={"id": incomplete})})
    assert error.code == "CONFIG_INVALID"
    assert error.problems == (f"classification.yaml: tables.a.columns.id.{name}: missing",)


@pytest.mark.parametrize("name", ["mode", "key", "depends_on", "columns"])
def test_every_table_attribute_is_required(load, name):
    incomplete = table()
    del incomplete[name]
    assert error_from(load, {"a": incomplete}).code == "CONFIG_INVALID"


@pytest.mark.parametrize("change", [
    {"type": "timestamp"}, {"type": "varchar(12)"}, {"type": "string"}, {"type": "decimal(10)"},
    {"type": "string(0)"}, {"type": "integer\n"}, {"type": "fixed_string(max)"},
    {"nullable": "no"}, {"nullable": None}, {"action": "encrpt"}, {"class": "pii"},
    {"extra": 1}, {"rules": {"regx": "a"}}, {"rules": {"regex": "("}},
])
def test_bad_column_is_refused(load, change):
    assert error_from(load, {"a": table(columns={"id": column(**change)})}
                      ).code == "CONFIG_INVALID"


@pytest.mark.parametrize("change", [
    {"key": []}, {"key": ["other"]}, {"key": ["id", "id"]}, {"mode": "ful"}, {"columns": {}},
])
def test_bad_table_is_refused(load, change):
    assert error_from(load, {"a": table(**change)}).code == "CONFIG_INVALID"


def test_other_bad_content_is_refused(load):
    assert error_from(load, {}).code == "CONFIG_INVALID"
    assert error_from(load, {"a": table()}, version=0).code == "CONFIG_INVALID"
    assert error_from(load, {"a": table()}, on_unknown_column="allow").code == "CONFIG_INVALID"


@pytest.mark.parametrize("text", ["", "[]", "a: [", "version: 1\nversion: 2\n", "\x00"])
def test_malformed_file_is_refused(load, text):
    (load.dir / "classification.yaml").write_text(text, encoding="utf-8")
    assert error_from(load_config, load.dir).code == "CONFIG_INVALID"


def test_missing_file_is_refused(load):
    error = error_from(load_config, load.dir)
    assert error.problems == ("classification.yaml: cannot be read",)


def test_repeated_column_is_refused(load):
    text = (REAL / "classification.yaml").read_text(encoding="utf-8")
    line = next(x for x in text.splitlines() if x.strip().startswith("first_name:"))
    (load.dir / "classification.yaml").write_text(text.replace(line, f"{line}\n{line}"),
                                                  encoding="utf-8")
    assert "invalid YAML" in error_from(load_config, load.dir).problems[0]


def test_errors_do_not_repeat_values(load):
    error = error_from(load, {"a": table(columns={"id": column(type="SECRET", action="SECRET")})})
    assert len(error.problems) == 2
    assert "SECRET" not in str(error)
    assert error.__context__ is None and error.__cause__ is None


# Extraction settings

@pytest.fixture
def load_source(load):
    def load_source(**changes):
        source = yaml.safe_load((REAL / "source.yaml").read_text(encoding="utf-8"))
        source["extraction"].update(changes)
        (load.dir / "source.yaml").write_text(yaml.safe_dump(source), encoding="utf-8")
        return load({"a": table()}).source.extraction
    return load_source


def test_extraction_settings_are_read(load_source):
    settings = load_source()
    assert (settings.window.start, settings.window.end) == ("22:00", "04:00")
    assert settings.window.timezone == "Asia/Kolkata"
    assert settings.token_retry.max_attempts == 5


@pytest.mark.parametrize("change", [
    {"window": "22:00-04:00"},
    {"window": {"start": "22:00", "end": "22:00", "timezone": "UTC"}},
    {"window": {"start": "24:00", "end": "04:00", "timezone": "UTC"}},
    {"window": {"start": 1320, "end": "04:00", "timezone": "UTC"}},
    {"window": {"start": "22:00", "end": "04:00", "timezone": "Mars/Base"}},
    {"window": {"start": "22:00", "end": "04:00", "timezone": "../UTC"}},
    {"window": {"start": "22:00", "end": "04:00"}},
    {"max_batch_duration_minutes": 16}, {"max_batch_duration_minutes": 0},
    {"batch_rows": 0}, {"max_parallel": 0},
    {"token_retry": {"max_attempts": 0, "retry_after_minutes": 30}},
])
def test_bad_extraction_settings_are_refused(load_source, change):
    assert error_from(load_source, **change).code == "CONFIG_INVALID"


# Logical deletion and patients

@pytest.mark.parametrize("change", [
    {"type": "tinyint"}, {"nullable": True}, {"action": "drop"}])
def test_logical_delete_column_must_be_a_kept_boolean(load, change):
    bad = table()
    bad["columns"]["isDeleted"] = column(**{"type": "boolean", **change})
    assert "a: the logical-delete column" in str(error_from(load, {"a": bad}))


def test_logical_delete_column_is_required_on_every_table(load):
    bad = table()
    del bad["columns"]["isDeleted"]
    assert "b: the logical-delete column" in str(error_from(load, {"a": table(), "b": bad}))


def test_patient_table_is_found_by_its_token_column(load):
    tables = load({"people": patient(), "visit": visit("people")}).classification.tables
    assert tables["people"].holds_patients and not tables["visit"].holds_patients
    assert tables["visit"].patient_key == "patient"


@pytest.mark.parametrize("tables, message", [
    ({"visit": visit()}, "exactly one table"),
    ({"a": patient(), "b": patient()}, "exactly one table"),
    ({"people": patient(), "visit": visit()}, "visit: must depend on people"),
    ({"people": patient(), "visit": visit("people", mode="full")}, "must use change_tracking"),
])
def test_patient_references_are_checked(load, tables, message):
    assert message in str(error_from(load, tables))


# Column rules (F-05)

REASONS = [str(reason) for reason in Reason]


def test_project_rules_are_the_approved_ones():
    tables = load_config(REAL).classification.tables
    rules = tables["symptom_observation"].columns["severity"].rules
    assert (rules.min, rules.max, rules.reasons["range"]) == (1, 10, Reason.SEVERITY_RANGE)
    references = {(name, column): spec.rules.references for name, table in tables.items()
                  for column, spec in table.columns.items() if spec.rules.references}
    assert references == {("patient_provider_assignment", "provider_id"): "provider",
                          ("device_assignment", "device_id"): "wearable_device",
                          ("symptom_observation", "symptom_id"): "symptom_definition"}
    for name in ("patient_provider_assignment", "device_assignment"):
        assert tables[name].columns["patient_id"].rules.required


@pytest.mark.parametrize("order", [
    REASONS[1:], REASONS + REASONS[:1], REASONS[1:] + REASONS[1:2], REASONS[1:] + ["OTHER"], []])
def test_ac01_reason_order_must_be_complete(load, order):
    assert error_from(load, {"a": table()}, reason_order=order).code == "CONFIG_INVALID"


def test_reason_order_may_be_changed(load):
    order = load({"a": table()}, reason_order=REASONS[::-1]).classification.reason_order
    assert order[0] is Reason.LEAK_SCAN_HIT


@pytest.mark.parametrize("change, message", [
    ({"rules": {"regex": "a"}}, "regex needs a text column"),
    ({"type": "string(5)", "rules": {"min": 1}}, "min and max need a numeric column"),
    ({"type": "date", "rules": {"max": 1}}, "min and max need a numeric column"),
    ({"rules": {"min": 2, "max": 1}}, "min is above max"),
    ({"rules": {"unique": True}}, "unique is supported only"),
    ({"rules": {"reasons": {"required": "EHR_MISSING"}}}, "a rule that is not set"),
    ({"rules": {"min": 1, "reasons": {"regex": "EHR_FORMAT"}}}, "a rule that is not set"),
    ({"rules": {"required": True, "reasons": {"required": "PATIENT_HELD"}}}, "not a reason"),
    ({"rules": {"required": True, "reasons": {"required": "OTHER"}}}, "enum"),
    ({"rules": {"required": True, "reasons": {"unique": "EHR_DUPLICATE"}}}, "literal_error"),
])
def test_ac01_rule_that_cannot_be_applied_is_refused(load, change, message):
    error = error_from(load, {"a": table(columns={"id": column(), "x": column(**change)})})
    assert error.code == "CONFIG_INVALID" and message in str(error)


@pytest.mark.parametrize("rules", [{}, {"required": True}, {"unique": True}])
def test_token_column_must_be_required_and_unique(load, rules):
    people = patient()
    people["columns"]["ehr_id"]["rules"] = rules
    assert "must be required and unique" in str(error_from(load, {"people": people}))


def test_patient_table_must_be_keyed_by_patient(load):
    assert "key of the patient table" in str(error_from(load, {"p": patient(key=["ehr_id"])}))


def referring(*depends_on, kind="integer"):
    return table(*depends_on, columns={
        "id": column(), "ref": column(type=kind, rules={"references": "parent"})})


@pytest.mark.parametrize("tables, message", [
    ({"a": referring()}, "a.ref: must depend"),
    ({"a": referring(), "parent": table()}, "a.ref: must depend"),
    ({"a": referring("parent", kind="long"), "parent": table()}, "a.ref: its type differs"),
    ({"a": referring("parent"), "parent": table(
        key=["id", "n"], columns={"id": column(), "n": column()})}, "references a composite"),
])
def test_reference_must_be_checkable(load, tables, message):
    assert message in str(error_from(load, tables))


def test_referenced_tables_are_known(load):
    found = load({"a": referring("parent"), "parent": table()}).classification
    assert found.referenced_tables == {"parent"}


@pytest.mark.parametrize("name", ["gone", "id"])
def test_event_time_must_be_a_listed_time(load, name):
    assert "event_time" in str(error_from(load, {"a": table(event_time=name)}))


@pytest.mark.parametrize("days", [0, "90", None])
def test_review_age_must_be_a_positive_number(load, days):
    source = yaml.safe_load((REAL / "source.yaml").read_text(encoding="utf-8"))
    source["quarantine"]["review_after_days"] = days
    (load.dir / "source.yaml").write_text(yaml.safe_dump(source), encoding="utf-8")
    assert error_from(load, {"a": table()}).code == "CONFIG_INVALID"


# Dependencies

def test_tables_are_ordered_after_their_dependencies(load):
    order = load({"c": table("b"), "b": table("a"), "a": table()}).table_order
    assert order == ("a", "b", "c")


@pytest.mark.parametrize("tables, named", [
    ({"a": table("gone")}, "gone"),
    ({"a": table("a")}, "circular"),
    ({"a": table("c"), "b": table("a"), "c": table("b")}, "circular dependency: a, b, c"),
])
def test_bad_dependencies_are_refused(load, tables, named):
    error = error_from(load, tables)
    assert error.code == "DEPENDENCY_CONFIG_INVALID"
    assert named in str(error)


# One version per run

def test_loaded_configuration_does_not_change(load):
    first = load({"a": table()})
    second = load({"a": table(), "b": table()}, version=4)
    assert list(first.classification.tables) == ["a"]
    assert (first.classification.version, second.classification.version) == (3, 4)
    assert first.classification_sha256 != second.classification_sha256
    with pytest.raises(TypeError):
        first.classification.tables["b"] = None
    with pytest.raises(ValueError):
        first.classification.tables["a"].columns["id"].type = "long"


def source_error(load, change):
    source = yaml.safe_load((REAL / "source.yaml").read_text(encoding="utf-8"))
    change(source, source["tokenisation"])
    (load.dir / "source.yaml").write_text(yaml.safe_dump(source), encoding="utf-8")
    return error_from(load, {"a": table()})


@pytest.mark.parametrize("name", ["environment", "tokenisation"])
def test_f06_fr12_tokenisation_settings_have_no_default(load, name):
    error = source_error(load, lambda source, _: source.pop(name))
    assert (error.code, error.problems) == ("CONFIG_INVALID", (f"source.yaml: {name}: missing",))


@pytest.mark.parametrize("path, value", [
    ("environment", "Development"), ("environment", "test"), ("tokenisation.extra", 1),
    ("tokenisation.implementation", "none"), ("tokenisation.request_timeout_seconds", 0),
    ("tokenisation.request_timeout_seconds", float("inf")),
    ("tokenisation.max_parallel_requests", 0), ("tokenisation.retry.max_attempts", 0),
    ("tokenisation.retry.jitter", 1), ("tokenisation.retry.backoff_multiplier", 0.5),
])
def test_f06_badly_formed_setting_is_refused(load, path, value):
    def change(source, _):
        *parents, name = path.split(".")
        for parent in parents:
            source = source[parent]
        source[name] = value
    assert source_error(load, change).code == "CONFIG_INVALID"


@pytest.mark.parametrize("changes", [
    {"mapping_file": None}, {"mapping_file": "state/map.json"}, {"mapping_file": "other/a/b"},
    {"mapping_file": "state/../a/b"}, {"mapping_file": "/state/a/b"},
    {"mapping_file": r"C:\state\a\b"}, {"mapping_file": r"state\..\..\b"},
    {"token_pattern": "("}, {"implementation": "service"},
    {"implementation": "service", "mapping_file": None},
])
def test_f06_unusable_setting_is_refused(load, changes):
    error = source_error(load, lambda _, settings: settings.update(changes))
    assert error.code == "TOKEN_CONFIG_INVALID"


def test_f06_first_delay_above_the_longest_is_refused(load):
    error = source_error(load, lambda _, settings: settings["retry"].update(
        initial_delay_seconds=31))
    assert error.code == "TOKEN_CONFIG_INVALID"


@pytest.mark.parametrize("server", ["db.example", "localhost.example", "127.0.0.1",
                                    "localhost\n"])
def test_f06_ac21_stand_in_needs_a_localhost_source(load, server):
    error = source_error(load, lambda source, _: source["connection"].update(server=server))
    assert error.code == "TOKEN_STANDIN_PRODUCTION_BLOCKED"
