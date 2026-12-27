from pathlib import Path

import pytest
import yaml

from agent.config.loader import load_config
from agent.core.errors import ConfigError

REAL = Path(__file__).parents[1] / "config"


def column(**changes):
    return {"type": "integer", "nullable": False, "class": "operational", "action": "keep",
            **changes}


def table(*depends_on, **changes):
    return {"mode": "full", "key": ["id"], "depends_on": list(depends_on),
            "columns": {"id": column()}, **changes}


@pytest.fixture
def load(tmp_path):
    (tmp_path / "source.yaml").write_bytes((REAL / "source.yaml").read_bytes())

    def load(tables, **changes):
        content = {"version": 3, "on_unknown_column": "fail_table", "tables": tables, **changes}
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
