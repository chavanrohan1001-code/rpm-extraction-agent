

# F-03 — Source Schema Validation

**Status:** Built, except the deferred items in section 14  
**Feature:** F-03  
**Purpose:** Detect unexpected source schema changes before and during data extraction.

---

## 1. Problem Statement

Source systems can change their table structures without notifying downstream data engineering teams.

These changes may include:

- New columns being added.
- Existing columns being removed.
- Column names being changed.
- Column data types being modified.
- Column nullability being changed.
- Primary key definitions being modified.
- Configured source tables being removed or renamed.

An unexpected column may contain sensitive information that has not been considered in the existing data protection, masking, encryption, or transformation logic.

Similarly, a data type or nullability change may break downstream transformations, joins, or data processing.

F-03 must ensure that the actual source schema matches an explicitly approved schema contract before allowing extraction.

**The YAML configuration will be the single source of truth for the approved schema.**

F-03 will not maintain a separate schema fingerprint or historical schema baseline.

Schema changes must be reviewed and approved through a Git Pull Request (PR). The approved YAML version will be used by subsequent pipeline executions.

---

## 2. Functional Requirements

### FR-01 — YAML as the approved schema contract

The YAML configuration must define the expected schema for every configured source table.

For every table, the configuration must include:

- Table name.
- All expected column names.
- Data type for every column.
- Nullability for every column.
- Primary key definitions.
- Dependency relationships.

All columns must have explicitly defined data types and nullability.

F-03 must not accept an incomplete schema definition.

### FR-02 — Schema validation before extraction

Before extracting a configured table, F-03 must retrieve its actual schema through the Connector interface.

It must compare the source schema against the approved YAML schema.

The comparison must include:

1. Table existence.
2. Column names.
3. Column data types.
4. Column nullability.
5. Primary key definitions.

Any unexpected or incompatible schema difference must cause the affected table to fail validation.

### FR-03 — Column name validation

F-03 must detect:

- Columns present in the source but missing from YAML.
- Columns defined in YAML but missing from the source.
- Renamed columns.

A renamed column must be reported as one missing column and one unexpected column.

Column names will be compared using exact, case-sensitive matching.

Column order alone will not be considered a schema change.

### FR-04 — Data type validation

Data types for all columns must be compared against the types defined in YAML.

Examples of schema changes:

- `string` to `integer`.
- `integer` to `long`.
- `decimal(10,2)` to `decimal(18,4)`.
- `timestamp` to `string`.

A mismatch must fail the affected table.

F-03 must use a consistent type-comparison strategy across supported connectors.

Source-specific type representations may require normalization before comparison.

### FR-05 — Nullability validation

Nullability must be defined for every column in YAML.

F-03 must compare the source nullability metadata against the approved YAML definition.

For example:

```yaml
ehr_id:
  type: string
  nullable: false
```

If the source changes `ehr_id` from non-nullable to nullable, F-03 must detect the difference and fail the table.

If a connector cannot retrieve nullability metadata, F-03 must not silently assume that the source matches the YAML contract.

### FR-06 — Primary key validation

F-03 must validate the source primary key definition against the YAML configuration.

It must detect:

- Primary key additions.
- Primary key removals.
- Primary key column changes.
- Composite key changes.
- Primary key ordering changes, if key order is part of the approved contract.

A key mismatch must fail the affected table.

### FR-07 — YAML change approval

Schema changes must be approved through a Git Pull Request.

The process must be:

1. F-03 detects a schema mismatch.
2. The affected table fails.
3. A structured alert is generated.
4. The schema change is investigated.
5. YAML is updated if the change is legitimate.
6. A Pull Request is submitted.
7. Authorized reviewers approve the change.
8. The approved configuration is deployed.
9. A subsequent pipeline execution loads the new YAML version.
10. F-03 validates the source against the new approved schema.

F-03 does not implement the Git PR workflow itself.

It consumes the approved configuration artifact.

There will be no separate fingerprint acceptance command or manual fingerprint update operation.

### FR-08 — Immutable YAML version per execution

Every pipeline execution must load one approved YAML version.

The loaded configuration must remain unchanged for the entire execution.

If a new YAML version is deployed while a pipeline execution is running, the existing execution must continue using the version it loaded at startup.

The new version will only apply to subsequent executions.

Each execution must record:

- Execution ID.
- YAML configuration version.
- Git commit SHA or equivalent immutable configuration reference.
- Execution start timestamp.

### FR-09 — Dependency validation

F-03 must retain dependency support.

A table must not proceed when one of its required upstream tables has failed.

Dependency validation must support:

- Direct dependencies.
- Transitive dependencies.
- Unknown dependency detection.
- Circular dependency detection.
- Missing configured tables.
- Dependency failure reporting.

If an upstream table fails validation, its direct and indirect dependent tables must be blocked.

Independent tables must continue processing.

### FR-10 — Runtime schema validation

A schema may change after initial validation but before extraction is completed.

F-03 must detect this situation.

The system must:

1. Capture the source schema during initial validation.
2. Perform extraction using the approved YAML contract.
3. Re-read the source schema before committing the extracted output.
4. Compare the current source schema with the initially captured schema.
5. Fail the affected table if a difference is detected.
6. Prevent the affected table's output from being committed.
7. Block its direct and indirect dependents.
8. Allow independent tables to continue.

The comparison must cover all schema properties managed by F-03, not just column names.

The implementation must use staged or atomic output handling so that a failed runtime validation does not leave partially committed table output.

### FR-11 — Unconfigured source tables

If the source contains a table that is not defined in YAML:

- F-03 must identify it.
- F-03 must generate a structured alert.
- The unconfigured table must not be extracted.
- The pipeline must continue processing other configured tables.

An unconfigured source table must never be automatically added to YAML.

### FR-12 — Structured alerts

F-03 is responsible for producing structured, coded alerts.

Alert delivery is outside the scope of F-03.

Each alert must contain enough information for another component to deliver the alert and for an engineer to investigate the issue.

Alerts must never contain actual source row values or sensitive personal information.

---

## 3. Constraints and Design Principles

### C-01 — Fail closed

Unexpected schema changes must stop the affected table.

F-03 must never silently accept an unapproved schema change.

### C-02 — YAML is the single source of truth

All expected schema properties must be maintained in YAML.

There must be no separate fingerprint repository, fingerprint file, or fingerprint comparison process.

### C-03 — Approved configuration only

Pipeline executions must use an approved, immutable YAML configuration version.

Unreviewed changes must not become the active schema contract.

### C-04 — Independent table processing

A failure in one table must not automatically stop unrelated tables.

Only tables directly or indirectly dependent on the failed table must be blocked.

Exception: a critical token failure stops every table (F-06, FR-07).

### C-05 — Connector abstraction

`agent/core` must interact with source systems only through the Connector protocol.

F-03 must not contain database-specific schema retrieval logic.

Connectors are responsible for exposing source metadata in a consistent representation.

### C-06 — No source row values in schema alerts

Schema validation and alert generation must operate only on schema metadata.

Alerts may contain:

- Table names.
- Column names.
- Expected data types.
- Actual data types.
- Expected nullability.
- Actual nullability.
- Key definitions.
- Error codes.
- Execution identifiers.
- Configuration version.

They must not contain source row values, PHI, or PII.

### C-07 — Runtime output safety

A table that fails runtime schema validation must not have its output committed.

Independent tables may still complete successfully.

### C-08 — Configuration integrity

F-03 must validate the YAML structure before using it.

Invalid or incomplete YAML must prevent the affected execution from proceeding.

---

## 4. Schema Comparison Rules

F-03 must compare the actual source schema with the approved YAML schema.

| Schema property | Defined in YAML | Compared against source | Failure on mismatch |
|---|---|---|---|
| Table name | Yes | Yes | Yes |
| Column names | Yes | Yes | Yes |
| Column data types | Yes, all columns | Yes | Yes |
| Column nullability | Yes, all columns | Yes | Yes |
| Primary key columns | Yes | Yes | Yes |
| Primary key order | Yes | Yes | Yes, if order is contractual |
| Column order | No | No | No |
| Default values | No | No | No |
| Collation | No | No | No |

### Comparison behaviour

**First execution**

There is no special first-run fingerprint process.

F-03 validates the source directly against YAML, just as it does in every subsequent execution.

**Column added**

A column present in the source but absent from YAML is an unexpected column.

The table fails.

**Column removed**

A column defined in YAML but absent from the source causes validation failure.

**Column renamed**

The old column is reported as missing and the new column as unexpected.

**Data type changed**

The table fails with `TYPE_MISMATCH`.

**Nullability changed**

The table fails with `NULLABILITY_MISMATCH`.

**Primary key changed**

The table fails with `KEY_CHANGED`.

**Column order changed**

No failure occurs solely because the source column order has changed.

---

## 5. YAML Configuration Structure

The contract is `config/classification.yaml`. It holds the schema next to the existing class,
action and rules of each column. An extract:

```yaml
version: 2
on_unknown_column: fail_table
tables:
  patient:
    mode: change_tracking
    key: [patient_id]          # in primary key order
    depends_on: []             # required, even when empty
    columns:
      patient_id: {type: integer, nullable: false, class: linkable, action: patient_key}
      last_modified_utc: {type: datetime(0), nullable: true, class: technical, action: technical}
      row_ver: {type: rowversion, nullable: false, class: technical, action: technical}
```

`nullable` records what the source allows. A column that is nullable in the source but must
have a value is handled by the rule `required: true` (F-05).

### General column types

| SQL Server | YAML |
|---|---|
| bit | `boolean` |
| tinyint, smallint, int, bigint | `tinyint`, `short`, `integer`, `long` |
| decimal(p,s), numeric(p,s) | `decimal(p,s)` |
| real, float | `float`, `double` |
| varchar(n), char(n) | `string(n)`, `fixed_string(n)` |
| nvarchar(n), nchar(n) | `unicode_string(n)`, `fixed_unicode_string(n)` |
| date, time(n) | `date`, `time(n)` |
| datetime2(n), datetimeoffset(n) | `datetime(n)`, `datetime_offset(n)` |
| timestamp, rowversion | `rowversion` |

- Sizes are part of the type. `max` is allowed for `string` and `unicode_string`.
- There is no `timestamp` type, because in SQL Server that name means `rowversion`.
- Any other source type fails its table with `TYPE_METADATA_UNSUPPORTED`.
- Inside `{...}`, put a type that contains a comma in quotes: `type: 'decimal(10,2)'`.

---

## 6. Dependency Management

Dependencies are defined in YAML.

For example:

```yaml
patient:
  depends_on: []

symptom_observation:
  depends_on:
    - patient
```

### Dependency behaviour

If `patient` fails schema validation:

| Table | Result | Reason |
|---|---|---|
| patient | Failed | Schema mismatch |
| symptom_observation | Blocked | Depends on patient |
| provider | Continue | Independent |
| wearable_device | Continue | Independent |

### Dependency graph validation

F-03 must validate the dependency graph before extraction.

It must identify:

- Unknown dependency references.
- Circular dependencies.
- Missing configured tables.
- Direct dependencies.
- Transitive dependencies.

A dependency configuration error must prevent unsafe processing.

### Configured dependencies

These match the foreign keys in the synthetic source database. Every other table has none.

| Table | Depends on |
|---|---|
| patient_provider_assignment | patient, provider |
| device_assignment | patient, wearable_device |
| symptom_observation | patient, symptom_definition |

Only genuine processing dependencies should be configured.

---

## 7. Schema Change Acceptance and Approval

The previous fingerprint-based acceptance mechanism is removed.

There is no `--accept` command.

There is no manual fingerprint replacement.

### Updated schema approval workflow

| Step | Action |
|---|---|
| 1 | Source schema changes |
| 2 | F-03 detects the mismatch |
| 3 | Affected table fails |
| 4 | Structured alert is generated |
| 5 | Engineering team investigates |
| 6 | YAML is updated if the change is legitimate |
| 7 | Pull Request is created |
| 8 | Authorized reviewers approve |
| 9 | New approved YAML version is deployed |
| 10 | Next execution loads the new version |
| 11 | F-03 validates against the approved contract |

### Important governance limitation

Because fingerprints are removed, F-03 cannot independently compare the source against a previously stored schema baseline.

If the source and YAML are both changed before the next execution, F-03 will see them as matching.

Therefore, Git history, PR approval, branch protection, and deployment controls are the primary governance mechanisms for approving schema changes.

The deployed YAML artifact must be traceable to its approved Git commit.

---

## 8. Edge Cases and Expected Behaviour

| Scenario | Expected behaviour |
|---|---|
| First execution | Compare source schema directly against YAML. |
| New source column | Fail affected table and generate alert. |
| Missing source column | Fail affected table and generate alert. |
| Renamed column | Report old column missing and new column unexpected. |
| Data type changed | Fail affected table. |
| Nullability changed | Fail affected table. |
| Primary key changed | Fail affected table. |
| Column order changed only | Continue. |
| Configured table removed | Fail that table and block its dependents. |
| Unconfigured source table found | Generate alert, do not extract, continue pipeline. |
| Configured table renamed | Old table is missing; new table is unconfigured. |
| Invalid YAML | Fail configuration validation before extraction. |
| Unknown dependency | Fail configuration validation. |
| Circular dependency | Fail configuration validation. |
| Dependency table fails | Block direct and transitive dependents. |
| Independent table passes | Continue processing. |
| YAML updated during execution | Continue using the initially loaded YAML version. |
| Source schema changes during extraction | Fail affected table and block dependents. |
| Connector cannot read schema | Stop affected execution according to the source metadata retrieval failure policy. |
| Connector cannot determine nullability | Do not silently accept; report metadata validation failure. |
| Source type representation differs | Normalize using the approved type mapping before comparison. |

---

## 9. Error Handling

F-03 must return structured errors with consistent codes and messages.

### Error code definitions

| Error code | Meaning | Expected action |
|---|---|---|
| `SOURCE_SCHEMA_READ_FAILED` | Connector cannot retrieve source schema. | Fail affected execution or table according to failure scope. |
| `UNLISTED_TABLE` | Source contains a table absent from YAML. | Alert and continue. |
| `TABLE_NOT_FOUND` | Configured table is missing from source. | Fail table and block dependents. |
| `UNLISTED_COLUMN` | Source contains a column absent from YAML. | Fail table. |
| `MISSING_COLUMN` | YAML defines a column missing from source. | Fail table. |
| `TYPE_MISMATCH` | Actual data type differs from YAML. | Fail table. |
| `NULLABILITY_MISMATCH` | Actual nullability differs from YAML. | Fail table. |
| `KEY_CHANGED` | Primary key definition differs from YAML. | Fail table. |
| `DEPENDENCY_FAILED` | An upstream dependency failed. | Block dependent table. |
| `DEPENDENCY_CONFIG_INVALID` | Dependency graph contains an invalid reference or cycle. | Fail configuration validation. |
| `SCHEMA_CHANGED_DURING_RUN` | Schema changed after initial validation. | Fail table and block dependents. |
| `CONFIG_INVALID` | YAML is malformed or incomplete. | Fail configuration validation. |
| `CONFIG_VERSION_INVALID` | Approved configuration version cannot be verified. | Stop execution. |
| `TYPE_METADATA_UNSUPPORTED` | Connector cannot provide the required type metadata. | Fail validation. |
| `NULLABILITY_METADATA_UNAVAILABLE` | Connector cannot provide required nullability metadata. | Fail validation. |

### Structured alert format

An alert should contain the following fields:

```json
{
  "alert_code": "TYPE_MISMATCH",
  "severity": "HIGH",
  "message": "Source column data type does not match the approved YAML schema.",
  "table_name": "patient",
  "column_name": "created_at",
  "expected_type": "timestamp",
  "actual_type": "string",
  "execution_id": "run-101",
  "config_version": "1.0",
  "action_required": "Review the source schema and submit an approved YAML change."
}
```

### Alert contract requirements

Every alert must have:

- A stable error code.
- A human-readable message.
- A severity.
- A table name, where applicable.
- A column name, where applicable.
- Expected and actual metadata, where applicable.
- An execution ID.
- The configuration version.
- An action-required description.

F-03 generates the alert structure but does not send email, Teams notifications, or other notifications.

### Error scope

Errors must be scoped appropriately:

- A table-specific schema mismatch fails that table.
- Its direct and indirect dependents are blocked.
- Independent tables continue.
- Invalid global configuration prevents the execution from starting.
- An unconfigured source table produces an alert without stopping configured tables.

---

## 10. Runtime Schema Change Handling

Initial validation alone is insufficient because the source schema may change while extraction is running.

F-03 must retain the schema captured during initial validation for the duration of the table execution.

Before committing extracted output:

1. Re-read the source schema.
2. Compare it against the initial schema snapshot.
3. Detect any structural difference.
4. If a difference exists, fail the table.
5. Do not commit the affected table's staged output.
6. Block direct and indirect dependents.
7. Continue independent table processing.

The runtime comparison must include:

- Column names.
- Column data types.
- Nullability.
- Primary key definitions.

The implementation must account for source transaction isolation and the possibility that the schema changes during a long-running extraction. A before-and-after comparison is a detection mechanism, not a guarantee of a consistent source snapshot.

If the source system supports snapshot or transactionally consistent extraction, the Connector should use it where appropriate.

---

## 11. Impact on Other Features

### F-01 — Configuration Loader

F-01 must support:

- Loading column definitions.
- Loading data types.
- Loading nullability.
- Loading primary keys.
- Loading table dependencies.
- Validating required schema properties.
- Validating dependency references.
- Detecting circular dependencies.
- Exposing the immutable configuration version to F-03.

Invalid configuration must be rejected before extraction.

### F-02 — Connector Interface

The Connector protocol must expose enough metadata to support F-03.

The schema representation must include:

- Table name.
- Column names.
- Data types.
- Nullability.
- Primary key definitions.

The Connector must also support discovering source tables that are not configured in YAML.

Source-specific type names must be normalized into a consistent representation before comparison.

`agent/core` must continue using only the Connector protocol.

### F-03 — Schema Validation Module

`agent/core/schema.py` must:

- Retrieve actual source schema through the Connector.
- Compare source schema against YAML.
- Identify schema differences.
- Generate structured validation results.
- Generate coded alerts.
- Determine failed and blocked tables.
- Support runtime schema comparison.
- Return table-level validation outcomes.

No fingerprint storage or fingerprint comparison is required.

### F-13 — CLI

The previous `--accept` command is no longer required.

The CLI should expose schema validation or diagnostic functionality, subject to the existing CLI design.

A schema check must never silently modify or approve YAML.

---

## 12. Exit Codes

The following exit-code proposal applies to schema validation execution:

| Exit code | Meaning |
|---|---|
| `0` | All configured tables passed; unconfigured source tables may have generated warnings. |
| `1` | One or more configured tables failed validation or were blocked. |
| `2` | Source connection or required schema retrieval failed. |
| `3` | YAML configuration or dependency graph is invalid. |

The separate fingerprint-corruption exit code is removed because fingerprint storage no longer exists.

The final implementation should preserve any existing repository-wide CLI exit-code conventions where they differ.

---

## 13. Acceptance Criteria

### AT-01 — Successful schema validation

Given a configured table whose actual schema matches YAML,

When F-03 validates the table,

Then the table passes validation.

### AT-02 — Unexpected column

Given a source table containing a column absent from YAML,

When F-03 validates the table,

Then the table fails with `UNLISTED_COLUMN`.

### AT-03 — Missing column

Given a YAML definition containing a column absent from the source,

When F-03 validates the table,

Then the table fails with `MISSING_COLUMN`.

### AT-04 — Data type mismatch

Given a source column whose type differs from YAML,

When F-03 validates the table,

Then the table fails with `TYPE_MISMATCH`.

### AT-05 — Nullability mismatch

Given a source column whose nullability differs from YAML,

When F-03 validates the table,

Then the table fails with `NULLABILITY_MISMATCH`.

### AT-06 — Primary key mismatch

Given a source primary key definition that differs from YAML,

When F-03 validates the table,

Then the table fails with `KEY_CHANGED`.

### AT-07 — Unconfigured source table

Given an additional source table absent from YAML,

When F-03 discovers source tables,

Then it generates `UNLISTED_TABLE`, does not extract that table, and continues processing configured tables.

### AT-08 — Dependency failure

Given `symptom_observation` depends on `patient`,

When `patient` fails validation,

Then `symptom_observation` is blocked with `DEPENDENCY_FAILED`.

Independent tables must continue.

### AT-09 — Dependency graph validation

Given an invalid dependency reference or circular dependency,

When F-01 validates the configuration,

Then the configuration is rejected before extraction.

### AT-10 — YAML version immutability

Given a pipeline execution using YAML version 1.0,

When YAML version 1.1 is deployed during execution,

Then the current execution continues using version 1.0.

The next execution may use version 1.1.

### AT-11 — Runtime schema change

Given a table that passed initial schema validation,

When its source schema changes before output commit,

Then the affected table fails with `SCHEMA_CHANGED_DURING_RUN`.

Its staged output must not be committed, and its direct and indirect dependents must be blocked.

### AT-12 — Structured alert

Given any schema validation failure,

When F-03 generates an alert,

Then the alert includes the appropriate error code, message, severity, execution ID, table/column metadata where applicable, and action-required information.

No source row values or PHI may appear in the alert.

### AT-13 — First execution

Given a configured table with no previous execution history,

When F-03 validates the table,

Then it compares the actual schema directly against YAML without creating or requiring a fingerprint.

### AT-14 — Invalid configuration

Given malformed or incomplete YAML,

When the configuration is loaded,

Then F-01 rejects it before extraction begins.

### AT-15 — Independent table processing

Given one table fails schema validation and another table has no dependency on it,

When the pipeline executes,

Then the independent table is allowed to continue.

### AT-16 — Connector abstraction

Given any supported source connector,

When F-03 retrieves schema metadata,

Then it interacts only through the Connector protocol and receives the required normalized schema representation.

---

## 14. Design Decisions

| # | Topic | Behaviour | Status |
|---|---|---|---|
| 1 | String length | Treat changes such as `VARCHAR(100)` to `VARCHAR(200)` as schema changes. | Agreed |
| 2 | Decimal precision and scale | Validate precision and scale, not just the broad decimal type. | Agreed |
| 3 | Composite key order | Treat `(patient_id, provider_id)` and `(provider_id, patient_id)` as different definitions. | Agreed |
| 4 | Nullability metadata unavailable | Fail closed rather than assume the source matches YAML. | Agreed |
| 5 | Type normalization | Define canonical types and source-specific mappings in the Connector layer. See section 5. | Agreed |
| 6 | Runtime consistency | Use a source snapshot or transactionally consistent extraction where supported. | Deferred to F-04 |
| 7 | Additional dependencies | Confirm actual relationships before adding proposed dependencies to production YAML. | Agreed; see section 6 |
| 8 | System tables | Tables shipped with the database engine do not raise `UNLISTED_TABLE`. | Agreed |
| 9 | Severity | `HIGH`, except `UNLISTED_TABLE`, which is `MEDIUM`. | Agreed |
| 10 | Configuration reference | Record the YAML version and the SHA-256 of `classification.yaml`. The hash identifies the file; it does not prove approval. | Agreed |

### Deferred

- FR-10 and AT-11: `recheck_schema()` detects the change, fails the table and blocks its
  dependents. Holding back staged output needs the pipeline and F-09.
- `CONFIG_VERSION_INVALID`: checking that the YAML came from an approved commit is deployment work.
- FR-08: the run details are printed by `check-schema`. Saving them is F-11.

### Additional implementation considerations

- Connector behaviour must be consistent across SQL Server and other supported sources.
- YAML schema validation must reject missing `type` or `nullable` attributes.
- Configuration version and Git commit SHA must be traceable to the approved deployment.
- Runtime output must use staging and commit controls to avoid partial output.
- Schema alerts must be safe for healthcare data and must not expose sensitive values.
- Column order must remain irrelevant unless a future requirement explicitly changes that rule.

---

## 15. Final Design Summary

The updated F-03 design follows a YAML-only schema contract.

| Area | Final design |
|---|---|
| Approved schema | YAML |
| Column names | Defined for all columns |
| Data types | Defined for all columns |
| Nullability | Defined for all columns |
| Primary keys | Defined in YAML |
| Dependencies | Retained in YAML |
| Schema approval | Git Pull Request |
| Configuration version | Immutable per execution |
| Fingerprints | Removed |
| Fingerprint storage | Removed |
| `--accept` command | Removed |
| First-run baseline | Not required |
| Schema comparison | Actual source schema against YAML |
| Runtime schema check | Required |
| Dependency blocking | Required |
| Independent table processing | Required |
| Unconfigured source tables | Alert and continue |
| Alert generation | Structured and coded |
| Alert delivery | Outside F-03 scope |

**Core principle:**

F-03 must never process a configured table unless its actual source schema matches the approved YAML contract. Any unexpected schema change must be detected, reported, and handled without allowing unsafe downstream processing.
