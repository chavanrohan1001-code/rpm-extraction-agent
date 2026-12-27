"""F-13: command line entry point. The only place concrete classes are wired together."""
import argparse
import json
from pathlib import Path
from typing import Any

from agent.config.loader import Config, load_config
from agent.connectors.sqlserver import SqlServerConnector, SqlServerSettings
from agent.core.errors import ConfigError, ConnectorError
from agent.core.schema import RunContext, SchemaReadError, Status, check_schema

OK, TABLES_FAILED, SOURCE_FAILED, CONFIG_FAILED = range(4)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="agent")
    parser.add_argument("command",
                        choices=["validate-config", "check-schema", "run", "reprocess"])
    parser.add_argument("--config-dir", type=Path, default=Path("config"))
    parser.add_argument("--source")
    parser.add_argument("--mode", choices=["full", "incremental"])
    parser.add_argument("--run")
    args = parser.parse_args(argv)
    if args.command in ("run", "reprocess"):
        raise SystemExit(f"'{args.command}' is not implemented yet")
    try:
        config = load_config(args.config_dir)
        settings = _settings(config)
    except ConfigError as error:
        _print({"error_code": error.code, "problems": list(error.problems)})
        raise SystemExit(CONFIG_FAILED)
    if args.command == "validate-config":
        _print({"config_version": str(config.classification.version),
                "config_sha256": config.classification_sha256,
                "tables": list(config.table_order)})
        raise SystemExit(OK)
    raise SystemExit(_check_schema(config, settings))


def _check_schema(config: Config, settings: SqlServerSettings) -> int:
    run = RunContext.start(config)
    result: dict[str, Any] = {
        "execution_id": run.execution_id,
        "started_at": run.started_at.isoformat(),
        "config_version": run.config_version,
        "config_sha256": run.config_sha256,
    }
    tables = {name: tuple(table.columns) for name, table in config.classification.tables.items()}
    try:
        with SqlServerConnector(settings, tables) as connector:
            report = check_schema(connector, config, run)
    except SchemaReadError as error:
        _print({**result, "tables": {}, "alerts": [error.alert.to_dict()]})
        return SOURCE_FAILED
    _print({**result, "tables": report.tables,
            "alerts": [alert.to_dict() for alert in report.alerts]})
    passed = all(status is Status.PASSED for status in report.tables.values())
    return OK if passed else TABLES_FAILED


def _settings(config: Config) -> SqlServerSettings:
    connection = config.source.connection
    try:
        return SqlServerSettings(
            connection.server, connection.database, connection.db_schema, connection.driver,
            connection.authentication, connection.encrypt, connection.validate_certificate)
    except ConnectorError as error:
        code = error.code
    raise ConfigError("CONFIG_INVALID", [f"source.yaml: connection: {code}"])


def _print(result: dict[str, Any]) -> None:
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
