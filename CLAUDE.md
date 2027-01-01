# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

# RPM extraction agent

Extracts remote patient monitoring data from a provider's SQL Server, separates and
protects identity data, and writes Parquet files plus a manifest to staging.

Build one feature (F-01 to F-13) at a time. Each is specified in `docs/NN_name.md`, where NN is
the feature number (`docs/02_source_connector.md` is F-02), with its decisions and error codes.
`docs/spec.md` is the index: feature status, shared decisions and work left for later features.
F-01 and F-13 have no file of their own: they are partly specified in sections 11 and 12 of
`docs/03_schema_check_setup.md` and sections 4 and 10 of `docs/04_data_extraction.md`,
section 3 of `docs/05_data_validation_quarantine.md` and section 5 of `docs/06_tokenisation.md`.
If a feature has no document, stop and ask for one. Do not infer requirements from the stubs.
`docs/feature-briefs.md` is empty and specifies nothing.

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
Activate it, or call `.venv312\Scripts\python.exe -m pytest` directly.

    pip install -e ".[dev]"
    pytest
    pytest tests/test_architecture.py::test_core_has_no_driver_or_cloud_imports   # one test
    agent validate-config
    agent check-schema  # prints JSON; exit 0 passed, 1 table failed, 2 source, 3 configuration

`agent run` and `agent reprocess` are still stubs. `check-schema` stops with `WRITE_PERMISSION`
if your Windows account can write to the source, which includes administrators. This is intended.

Integration tests are skipped unless `RPM_TEST_SQLSERVER` is set. Run
`tests/sql/setup_test_db.sql` as an administrator, and again whenever it changes (the command is
in its header), then:

    $env:RPM_TEST_SQLSERVER = 'localhost\SQLEXPRESS'; pytest -m integration

They empty and refill tables in `RPM_Connector_Test` only, and briefly turn its snapshot isolation off.

No linter or formatter is configured.

## Architecture
Most modules are stubs whose docstring names the feature they belong to (`F-xx`).
Search for the feature number to find where its code goes.

- `agent/core/schedule.py` runs all tables: window, dependencies, concurrency, alerts and exit code.
  `agent/core/pipeline.py` extracts one table in units. Both see only the protocols in
  `core/interfaces.py`. `Output`, `StateStore`, `TokenRegistry` and `IdentityRegistry` exist only
  as fakes in `tests/fakes.py` until F-09, F-11, OD-06 and F-07, so only the tests call
  `run_extraction()`. `agent/cli.py` is the only place concrete classes are wired together.
- `config/source.yaml` describes the connection and extraction settings.
  `config/classification.yaml` drives behaviour per table: `mode` (`full` or
  `change_tracking`), `key`, `depends_on`, and a `type`, `nullable`, `class`, `action`
  and optional `rules` per column. A schema difference or unlisted column fails that table and
  blocks the tables that depend on it (`agent/core/schema.py`). Any edit to
  `classification.yaml`, even a comment, changes the SHA-256 that identifies a run. It is the
  approved schema contract, so change it only through a pull request.
- Tables get their role from column actions, never their name: the patient table is the one with a
  `tokenise` column (`holds_patients`), and any other table with a `patient_key` column depends on
  patient tokens. Use these properties of the loaded config (`agent/config/loader.py`).
- `agent/core/tokens.py` (`TokenIssuer`) gives each patient unit its tokens after validation and before
  staging, and the unit is committed only if every accepted patient has one. It makes its own
  retries, so its errors must not be `retryable`. Never create a token for a rejected patient version.
- Dependent rows hold only `patient_id`, so tokens are looked up by `patient_id` through the registry's
  patient links. A dependent row whose patient has no token is quarantined as `TOKEN_MISSING`.
- A code in `STOP_RUN_CODES` stops every table, also independent ones. Ask `_may_start()` before any new
  kind of unit. `TokenRegistry` marks a conflict in the same step that finds it, and never changes a token.
- The stand-in tokeniser needs `environment: development` and a localhost source (`agent/config/loader.py`).
  Until the production client exists, every other source is refused with exit 3.
- Planned: classification splits each row into identity, clinical and token inputs. Clinical
  output is leak-scanned before it is finalised, and the manifest is written last.
- `Position` is opaque: only the connector reads inside it. Other code stores it and passes it back.
- All source reads go through `Connector.snapshot()`. Never retry a statement inside a snapshot:
  repeat the whole unit in a new one. Units of a pass share one starting position, and the
  checkpoint moves only to the target fixed by the first unit. Rows can be read twice, so
  loading must be by key and change version.
- A unit is committed, then its quarantine is saved, then its progress. Keep that order.
- A `full` table is one unit in one snapshot. Its valid rows are published together or not at
  all, and rejected rows are quarantined. It has no checkpoint or change
  versions. Its quarantined rows are not retried separately, because every run reads the whole
  table again.
- `_validate` in `pipeline.py` checks every row before staging: types, then YAML rules
  (`core/validate.py`), then lookups for holds, tokens, references and EHR-IDs. `reason_order` in the
  YAML picks the one `Reason` a record gets. EHR-IDs are registered last. Encryption and the leak
  scan (F-07, F-08) must also run before `Output` writes any file.
- `QuarantineRecord` is keyed by table and key and holds the latest rejected version, never the EHR-ID
  or row values. Its reason decides when it is retried (`_due`). An open record of the patient
  table is the hold on that patient; do not add a second list.
- A rejected row with `isDeleted = true` is still committed as a deletion record without its row
  (`is_deletion_record`), so that an earlier version does not stay active.
- A rule the engine cannot apply must be refused by the loader, never skipped. A new `Reason` goes in
  `core/interfaces.py`, `reason_order` in the YAML and, if a rule may give it, `_RULE_REASONS`.
- Unknown exceptions become a bare code (`_guarded`), because their text can hold row values.
- A new extraction error code also needs alert text in `_TEXT` and, if it should not exit 1,
  a place in `_COMMIT_CODES` or `_SOURCE_CODES` (`agent/core/schedule.py`).
- Extract only tables that are `PASSED`. `recheck_schema()` runs before every commit.
- `describe_schema()` returns all non-system tables, including unconfigured ones, and leaves out
  missing tables. Reads select only the columns listed in the YAML.
- `Column.type` is the general type compared with the YAML. `Column.native_type` is used in SQL
  (`CAST` in `_after_key`), so it must stay a valid native type. A new general type goes in both
  the connector's `_GENERAL_TYPES` and the loader's `_COLUMN_TYPE`.
- Source failures are raised as `ConnectorError` with a code, table and SQLSTATE only.
  Never attach driver text, because it can contain row values. Build the coded error inside
  `except`, but raise it after the block, so the original is not kept as `__cause__` or
  `__context__`. `ConfigError` follows the same rule: name fields and tables, never values.
- Connectors are not thread-safe: use one per worker.
- `KeyWrapper` deliberately has no unwrap, so the agent cannot decrypt its own output. Do not add one.
- Test the engine through the `world` and `make_world` fixtures (`tests/conftest.py`), which run
  `run_extraction()` on the in-memory services in `tests/fakes.py`. A changed protocol in
  `core/interfaces.py` needs its fake changed too.
- `tests/test_architecture.py` enforces the core import rule by searching file text,
  so a banned string fails even in a comment. It checks only a few strings; the rule is broader.
- `agent/state/` is source code (run ledger). `state/` and `staging/` at the repo root
  are git-ignored runtime output, so run the agent from the root.
