# RPM extraction agent: specification index

The agent is specified and built one feature at a time. Each feature has its own document,
`docs/NN_name.md`, which holds its requirements, decisions and error codes. This file lists
them, with the decisions that affect more than one feature. A feature without a document has
no agreed requirements yet.

## Features
| Feature | Document | Status |
|---|---|---|
| F-01 Configuration loader | Section 11 of the F-03 document | Partly built: what F-03 needs |
| F-02 Source connector | [02_source_connector.md](02_source_connector.md) | Built (SQL Server) |
| F-03 Source schema validation | [03_schema_check_setup.md](03_schema_check_setup.md) | Built, except the items below |
| F-13 Command line | Section 12 of the F-03 document | `validate-config` and `check-schema` only |

## Decisions that affect several features
- `config/classification.yaml` is the approved schema contract. Changes go through a pull request.
- YAML uses the general column types listed in the F-03 document, never a database's own names.
- Configuration is loaded once per run. The run is identified by an execution ID, the YAML
  version and the SHA-256 of `classification.yaml`.

## Left for later features
| Item | Needed from |
|---|---|
| Call `recheck_schema()` before output is committed, and commit a table only if it is still `PASSED` | Pipeline, F-09 |
| Commit upstream tables before the tables that depend on them | Pipeline, F-09 |
| Save each run's execution ID, start time, YAML version and hash | F-11 |
| Read from a consistent snapshot where the source supports it | F-04 |
| Prove that the YAML came from an approved commit (`CONFIG_VERSION_INVALID`) | Deployment |
| Deliver alerts | Not assigned |
