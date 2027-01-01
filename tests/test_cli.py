import json
from dataclasses import replace
from pathlib import Path

import pytest

from agent import cli
from agent.config.loader import load_config
from agent.core.errors import ConfigError, ConnectorError
from agent.core.interfaces import Column, TableSchema

CONFIG = Path(__file__).parents[1] / "config"


class Source:
    def __init__(self):
        tables = load_config(CONFIG).classification.tables
        self.tables = {name: TableSchema({c: Column(spec.type, "native", spec.nullable)
                                          for c, spec in table.columns.items()}, table.key)
                       for name, table in tables.items()}
        self.error = None

    def __call__(self, settings, tables):       # takes the place of the connector class
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def describe_schema(self):
        if self.error:
            raise self.error
        return self.tables


@pytest.fixture
def source(monkeypatch):
    source = Source()
    monkeypatch.setattr(cli, "SqlServerConnector", source)
    return source


@pytest.fixture
def agent(capsys):
    def agent(command, config_dir=CONFIG):
        with pytest.raises(SystemExit) as stopped:
            cli.main([command, "--config-dir", str(config_dir)])
        return stopped.value.code, json.loads(capsys.readouterr().out)
    return agent


def test_validate_config(agent):
    code, output = agent("validate-config")
    assert code == 0
    assert len(output["tables"]) == 8


@pytest.mark.parametrize("command", ["validate-config", "check-schema"])
def test_invalid_config_exits_3(agent, tmp_path, command):
    code, output = agent(command, tmp_path)
    assert (code, output["error_code"]) == (3, "CONFIG_INVALID")


def test_insecure_connection_is_refused():
    # Called directly: load_config() refuses this server first, because of the stand-in.
    config = load_config(CONFIG)
    connection = config.source.connection.model_copy(update={"server": "db.example"})
    source = config.source.model_copy(update={"connection": connection})
    with pytest.raises(ConfigError) as caught:
        cli._settings(replace(config, source=source))
    assert caught.value.problems == ("source.yaml: connection: INSECURE_CONNECTION",)


@pytest.mark.parametrize("command", ["validate-config", "check-schema"])
@pytest.mark.parametrize("old, new", [
    ("environment: development", "environment: production"),
    (r"localhost\SQLEXPRESS", "db.example"),
])
def test_f06_ac20_stand_in_outside_development_exits_3(agent, source, tmp_path, command, old, new):
    for name in ("source.yaml", "classification.yaml"):
        text = (CONFIG / name).read_text(encoding="utf-8")
        (tmp_path / name).write_text(text.replace(old, new), encoding="utf-8")
    source.describe_schema = None          # reading the source would fail the test
    code, output = agent(command, tmp_path)
    assert (code, output["error_code"]) == (3, "TOKEN_STANDIN_PRODUCTION_BLOCKED")
    assert "db.example" not in str(output)


def test_check_schema_passes_with_a_warning(agent, source):
    source.tables["extra"] = TableSchema({}, ())
    before = (CONFIG / "classification.yaml").read_bytes()
    code, output = agent("check-schema")
    assert code == 0
    assert set(output["tables"].values()) == {"PASSED"}
    assert [alert["alert_code"] for alert in output["alerts"]] == ["UNLISTED_TABLE"]
    assert output["execution_id"] and output["config_sha256"] and output["started_at"]
    assert (CONFIG / "classification.yaml").read_bytes() == before


def test_failed_table_exits_1(agent, source):
    del source.tables["patient"]
    code, output = agent("check-schema")
    assert code == 1
    assert output["tables"]["patient"] == "FAILED"
    assert output["tables"]["symptom_observation"] == "BLOCKED"
    assert output["tables"]["provider"] == "PASSED"


def test_unreadable_source_exits_2(agent, source):
    source.error = ConnectorError("CONNECTION_FAILED")
    code, output = agent("check-schema")
    assert code == 2
    assert output["alerts"][0]["connector_code"] == "CONNECTION_FAILED"
