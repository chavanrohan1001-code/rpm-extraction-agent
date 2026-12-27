# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

# RPM extraction agent

Extracts remote patient monitoring data from a provider's SQL Server, separates and
protects identity data, and writes Parquet files plus a manifest to staging.

Build one feature (F-01 to F-13) at a time. Each is specified in `docs/NN_name.md`, where NN is
the feature number (`docs/02_source_connector.md` is F-02), with its decisions and error codes.
`docs/spec.md` is the index: feature status, shared decisions and work left for later features.
If a feature has no document, stop and ask for one. Do not infer requirements from the stubs.

## Rules
- Synthetic data only.
- Never log or write to disk: plaintext PII, EHR-ID, keys, tokens or row payloads.
  The one exception is the development tokeniser's mapping file under state/.
- Fail closed. An unlisted column or an unavailable tokeniser or key stops the work.
- The source database is read-only. No writes or DDL against it.
- `agent/core` imports no database driver or cloud SDK; it uses `core/interfaces.py`.
- Table and column names come from YAML, never hard-coded. Quote identifiers and
  pass values as SQL parameters.
- Certificate validation stays on except for localhost development.
- Each feature needs pytest tests before it counts as done.
- Ask before changing a feature document or a decision recorded in it.

## Commands
Requires Python 3.11 or later. Use `.venv312`; `.venv` is Python 3.10 and too old.

    pip install -e ".[dev]"
    pytest
    pytest tests/test_architecture.py::test_core_has_no_driver_or_cloud_imports   # one test
    agent validate-config
    agent check-schema  # prints JSON; exit 0 passed, 1 table failed, 2 source, 3 configuration

`agent run` and `agent reprocess` are still stubs. `check-schema` stops with `WRITE_PERMISSION`
if your Windows account can write to the source, which includes administrators. This is intended.

Integration tests are skipped unless `RPM_TEST_SQLSERVER` is set. Run
`tests/sql/setup_test_db.sql` once as an administrator (the command is in its header), then:

    $env:RPM_TEST_SQLSERVER = 'localhost\SQLEXPRESS'; pytest -m integration

They empty and refill tables in `RPM_Connector_Test` only.

No linter or formatter is configured.

## Architecture
Most modules are stubs whose docstring names the feature they belong to (`F-xx`).
Search for the feature number to find where its code goes.

- `agent/core/pipeline.py` runs one table through the stages and sees only the
  `Connector`, `Tokeniser` and `KeyWrapper` protocols in `core/interfaces.py`.
  `agent/cli.py` is the only place concrete classes are wired together.
- `config/source.yaml` describes the connection and extraction settings.
  `config/classification.yaml` drives behaviour per table: `mode` (`full` or
  `change_tracking`), `key`, `depends_on`, and a `type`, `nullable`, `class`, `action`
  and optional `rules` per column. A schema difference or unlisted column fails that table and
  blocks the tables that depend on it (`agent/core/schema.py`).
- Classification splits each row into identity, clinical and token inputs. Clinical
  output is leak-scanned before it is finalised, and the manifest is written last.
- `Position` is opaque: only the connector reads inside it. Other code stores it and passes it back.
- `describe_schema()` returns all non-system tables, including unconfigured ones, and leaves out
  missing tables. Reads select only the columns listed in the YAML.
- `Column.type` is the general type compared with the YAML. `Column.native_type` is used in SQL
  (`CAST` in `_after_key`), so it must stay a valid native type. A new general type goes in both
  the connector's `_GENERAL_TYPES` and the loader's `_COLUMN_TYPE`.
- Source failures are raised as `ConnectorError` with a code, table and SQLSTATE only.
  Never attach driver text, because it can contain row values.
- Connectors are not thread-safe: use one per worker.
- `KeyWrapper` deliberately has no unwrap, so the agent cannot decrypt its own output. Do not add one.
- `tests/test_architecture.py` enforces the core import rule by searching file text,
  so a banned string fails even in a comment. It checks only a few strings; the rule is broader.
- `agent/state/` is source code (run ledger). `state/` and `staging/` at the repo root
  are git-ignored runtime output, so run the agent from the root.
