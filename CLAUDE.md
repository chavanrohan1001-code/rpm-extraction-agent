# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

# RPM extraction agent

Extracts remote patient monitoring data from a provider's SQL Server, separates and
protects identity data, and writes Parquet files plus a manifest to staging.

Specification: docs/spec.md. Build one feature (F-01 to F-13) at a time, in the order in section 8.
If docs/spec.md is still the one-line placeholder, stop and ask for the real
specification before building a feature. Do not infer requirements from the stubs.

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
- Ask before changing the spec or any open decision in its section 7.

## Commands
Requires Python 3.11 or later.

    pip install -e ".[dev]"
    pytest
    pytest tests/test_architecture.py::test_core_has_no_driver_or_cloud_imports   # one test
    agent --help        # validate-config, check-schema, run, reprocess

No linter or formatter is configured.

## Architecture
Most modules are stubs whose docstring names the feature they belong to (`F-xx`).
Search for the feature number to find where its code goes.

- `agent/core/pipeline.py` runs one table through the stages and sees only the
  `Connector`, `Tokeniser` and `KeyWrapper` protocols in `core/interfaces.py`.
  `agent/cli.py` is the only place concrete classes are wired together.
- `config/source.yaml` describes the connection and extraction settings.
  `config/classification.yaml` drives behaviour per table: `mode` (`full` or
  `change_tracking`), `key`, and a `class`, `action` and optional `rules` per column.
  A schema difference or unlisted column fails that table.
- Classification splits each row into identity, clinical and token inputs. Clinical
  output is leak-scanned before it is finalised, and the manifest is written last.
- `Position` is opaque: only the connector reads inside it. Other code stores it and passes it back.
- `KeyWrapper` deliberately has no unwrap, so the agent cannot decrypt its own output. Do not add one.
- `tests/test_architecture.py` enforces the core import rule by searching file text,
  so a banned string fails even in a comment. It checks only a few strings; the rule is broader.
- `agent/state/` is source code (run ledger). `state/` and `staging/` at the repo root
  are git-ignored runtime output, so run the agent from the root.
