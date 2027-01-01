# RPM extraction agent: specification index

The agent is specified and built one feature at a time. Each feature has its own document,
`docs/NN_name.md`, which holds its requirements, decisions and error codes. This file lists
them, with the decisions that affect more than one feature. A feature without a document has
no agreed requirements yet.

## Features
| Feature | Document | Status |
|---|---|---|
| F-01 Configuration loader | Section 11 of the F-03 document, section 4 of the F-04 document, section 3 of the F-05 document, section 5 of the F-06 document | Partly built: what F-03 to F-06 need |
| F-02 Source connector | [02_source_connector.md](02_source_connector.md) | Built (SQL Server) |
| F-03 Source schema validation | [03_schema_check_setup.md](03_schema_check_setup.md) | Built, except the items below |
| F-04 Data extraction | [04_data_extraction.md](04_data_extraction.md) | Engine built; `agent run` waits for a token registry (F-06), F-09 and F-11 |
| F-05 Data validation and quarantine | [05_data_validation_quarantine.md](05_data_validation_quarantine.md) | Built in the engine; storage and the identity registry wait for F-07 and F-11 |
| F-06 Tokenisation | [06_tokenisation.md](06_tokenisation.md) | Token step and development stand-in built; the production client, registry and EHR-ID correction wait for OD-06 |
| F-13 Command line | Section 12 of the F-03 document | `validate-config` and `check-schema` only |

## Decisions that affect several features
- `config/classification.yaml` is the approved schema contract. Changes go through a pull request.
- YAML uses the general column types listed in the F-03 document, never a database's own names.
- Configuration is loaded once per run. The run is identified by an execution ID, the YAML
  version and the SHA-256 of `classification.yaml`.

## Left for later features
| Item | Needed from |
|---|---|
| Build the `Output` contract: staging, validation, commit and publish | F-09 |
| Build the `StateStore` contract: checkpoints, table leases, quarantine and audit records | F-11 |
| Build the F-05 parts of `StateStore`: reason codes, validation history, patient holds and accepted keys | F-11 |
| Build the `IdentityRegistry` contract: storage, and the HMAC key | F-11, F-07 |
| Put the token in clinical output, with `PatientTokens.tokens_for()` | F-08, F-09 |
| Load the HMAC secret for `HmacIdentityKeys` | F-07 |
| Store token audit entries | F-11 |
| Build the production tokenisation client, the Azure token registry and EHR-ID correction | F-06, after OD-06 |
| Report the keys of records rejected by the leak scan | F-08 |
| Accept deletion records, which have a key and `isDeleted` but no row | F-09 |
| Connect `run_extraction()` to `agent run` | F-13, after F-09 and F-11, a `TokenRegistry` (F-06) and the `IdentityRegistry` |
| Save each run's execution ID, start time, YAML version and hash | F-11 |
| Prove that the YAML came from an approved commit (`CONFIG_VERSION_INVALID`) | Deployment |
| Deliver alerts | Not assigned |
