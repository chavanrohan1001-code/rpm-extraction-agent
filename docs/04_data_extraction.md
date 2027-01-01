# F-04: Data extraction

**Status:** Engine built and tested with in-memory services. `agent run` waits for F-06, F-09 and F-11.
**Priority:** Critical

Source: F-04 Data Extraction Specification, as supplied, with the corrections listed in section 16.
Requirement, edge case and acceptance numbers are the same as in the supplied text.

## 1. Problem statement
The agent must extract the initial data and later changes from the configured tables without
losing records, mixing row versions or moving a checkpoint forward too early.

The guarantee is **current-state synchronisation**: the latest state of every row reaches the
output. It is not a history of every update made between runs.

### Scope
F-04 builds the extraction engine and defines the contracts it needs from features that do not
exist yet. Its tests use in-memory versions of those contracts.

| Part | Built by |
|---|---|
| Snapshot reads, paging, units, retry of a unit | F-04 |
| Scheduling: window, concurrency, dependency order | F-04 |
| Deciding when to commit, move a checkpoint, quarantine or retry | F-04 |
| Staging, validation and commit of output files | F-09, through the output contract |
| Checkpoints, table locks, quarantine store, audit records | F-11, through the state contract |
| Creating and saving patient tokens | F-06, through the token contract |
| Column rules, encryption, splitting and leak scan | F-05, F-07, F-08 |

F-04 does not redefine schema validation, token rules or dependencies.

### Terms
| Term | Meaning |
|---|---|
| Position | The connector's opaque change position. For SQL Server it holds a Change Tracking version |
| Checkpoint | The last position whose output is fully committed, one per table |
| Unit | The smallest piece of work that is committed or discarded as a whole |
| Pass | All units needed to move one table from its checkpoint to a new one |

## 2. Functional requirements

### FR-01: Full extraction
`time_zone`, `symptom_definition` and `provider` (`mode: full`) are read completely on every run,
from one consistent snapshot. The previous output stays until the new extraction succeeds (FR-16).
Rows that fail validation are left out and quarantined (F-05).

### FR-02: Incremental extraction
`patient`, `patient_provider_assignment`, `wearable_device`, `device_assignment` and
`symptom_observation` (`mode: change_tracking`) use SQL Server Change Tracking. For each table:

1. Keep a separate checkpoint.
2. Read the changes after that checkpoint.
3. Identify inserts, updates and physical deletes.
4. Read the current row for each insert and update.
5. Keep the source operation and change version in the metadata (FR-06).
6. Move the checkpoint only after the output is committed.

Change Tracking reports net changes, so intermediate updates to a key are not returned.

### FR-03: Initial load and handoff
There must be no gap between the initial load and the first incremental run.

1. Check that Change Tracking is enabled and valid for the table.
2. Save the starting position **before** reading any row.
3. Read the table in units, each from a consistent snapshot, and commit each unit.
4. When every unit is committed, make the **starting** position the checkpoint.
5. The next pass reads the changes after it.

Never replace the starting position with a later one because the load took a long time. Check that
it is still valid in every unit, not only at the end.

Example: the starting version is 100. Patient 101 is inserted at version 105 during the load. The
incremental pass starts from 100, so the patient is captured whether or not the load saw the row.

### FR-04: Dependency-aware extraction
Dependencies come from `depends_on` in `classification.yaml`. They apply to initial loads,
incremental passes, retries and recovery.

- A table starts only when **every** table it depends on is ready. Started or read is not enough.
- A parent is ready when its pass in this execution is committed. `patient` also needs its tokens
  created and saved.
- If a parent has not finished, the table is not started and reports `DEPENDENCY_NOT_READY`. If it failed or
  is blocked, the table is blocked with `DEPENDENCY_FAILED`, as in F-03.

This is a check on the whole table. A single record whose patient has no token is handled by FR-13.

### FR-05: Logical deletion
The source marks a deleted record with a Boolean column, `isDeleted`, and keeps the row. All eight
configured tables must have it.

- Type `boolean`, `nullable: false`. A source default of `false` is recommended.
- Its YAML action must be `keep`, so that the value reaches the output.
- A change from `false` to `true` arrives as an UPDATE. F-04 extracts the row with
  `isDeleted = true`, and later stages interpret it.
- F-04 never deletes a source or output record because `isDeleted` is `true`.

**Prerequisite:** no table in `classification.yaml` has this column today. It must be added to the
source tables and to the YAML together, through a pull request. If only one side changes, F-03 fails the
table with `UNLISTED_COLUMN` or `MISSING_COLUMN`. The source owner makes the source change; the
agent never alters the source.

### FR-06: Source operation metadata
Each extracted record carries:

| Field | Description |
|---|---|
| `table_name` | Source table |
| `record_key` | Primary key, as listed in the YAML |
| `source_operation` | `INSERT`, `UPDATE` or `DELETE`; empty for an initial load or full extraction |
| `change_version` | Change Tracking version; the starting version for an initial load; empty for a full extraction |
| `isDeleted` | The source flag; empty for a physical delete, which has no row |
| `extracted_at` | Extraction time in UTC |
| `execution_id` | Run identifier |
| `config_version` | YAML version used by the run |

A logical deletion:

```json
{
  "table_name": "patient",
  "record_key": {"patient_id": 101},
  "source_operation": "UPDATE",
  "change_version": 120,
  "isDeleted": true
}
```

A physical delete has `source_operation` `DELETE` and the key only. It is passed on, counted, and the
table continues. Later stages decide what to do with it. EHR-ID never appears in metadata.

### FR-07: Checkpoints
Each table has its own checkpoint, and one table's success never moves another's. Checkpoints must
support creation, update, recovery after an interruption, detection of an expired position, and
refusal of a competing update.

During a pass the state also holds the pass's target position and the last committed key, so that
work resumes at the next unit. These are progress, not a checkpoint.

### FR-08: Snapshot consistency
Change metadata and row values in a unit come from the same snapshot transaction. The source DBA
enables snapshot isolation. The agent checks it, and stops with `SNAPSHOT_TRANSACTION_FAILED`
if it is off.

One long transaction over a large table is not acceptable, so the snapshot covers a unit:

**Change-tracked tables**
1. Begin a snapshot transaction.
2. Check that the pass's starting position is still valid.
3. In the first unit only, capture the current position. It is the pass's target.
4. Read up to `batch_rows` changes after the starting position, in key order, after the last
   committed key, with their current rows.
5. Check the starting position again, then end the transaction. Change Tracking cleanup may have
   run during the read.
6. Stage, validate and commit the output, then save the last committed key.
7. After the last unit, move the checkpoint to the target.

Every unit uses the same starting position. Units have different snapshots, but nothing is missed:
a row changed after the target was captured has a later version, so the next pass returns it.
Do not filter out changes later than the target. Reading them twice is safe (FR-10).

**Initial load:** the same steps, but step 4 reads the table itself, and the checkpoint becomes the
starting position (FR-03).

A run that finishes an initial load or an interrupted pass then starts one new pass, if the window
is still open.

**Full tables:** every page is read in one snapshot transaction, and the whole table is one unit.
These are small reference tables. An unfinished read cannot continue in another snapshot, so it
starts again from the beginning.

### FR-09: Pagination
- Page by the primary key, in key order. Never use `OFFSET`.
- Composite keys use every key column, in the YAML order.
- Paging must not skip records, and must not repeat them within a snapshot.
- Primary keys are immutable.

### FR-10: Commit and recovery
The order is always: read, stage, validate, commit the output, save progress or the checkpoint.

- In the patient table, tokens are issued after validation and before staging (F-06, FR-03).
- Before a commit, call F-03's `recheck_schema()`. Commit only if the table is still `PASSED`.
- A crash after the commit but before the state is saved causes the unit to be replayed. Output
  writes must therefore be idempotent.
- A record is identified by table, key and change version. A repeated write of the same identity
  replaces the earlier one. For a key, the highest change version is the current state.
- Output and state cannot share one transaction, so replay is the recovery method.

### FR-11: Extraction windows
The window has a start time, an end time and a time zone, and may cross midnight. When it closes:

1. Start no new units.
2. Let active units finish, commit and save their state.
3. Stop, and resume in the next window.

A unit may last at most 15 minutes. At the limit it stops with `BATCH_TIMEOUT`, its uncommitted
work is discarded, and it can be run again. A unit is never partly committed. What the 15
minutes covers is an open question (section 13). Until it is settled, the limit applies to source reads.

A table left unfinished because the window closed is `INCOMPLETE`. This is planned, not a failure.

### FR-12: Batch size and concurrency
| Setting | Meaning |
|---|---|
| `batch_rows` | Most records in one unit. For a full table, most records in one page |
| `max_parallel` | Most units running at once |
| `max_batch_duration_minutes` | Longest duration of one unit |

Dependencies take precedence over concurrency. The units of one table run one after another, because
each continues from the previous key. Each worker has its own connector (F-02).

### FR-13: Missing patient token
Tables other than `patient` with a `patient_key` column need a patient token. The patient table is
recognised by its `tokenise` column, not by its name. If a record's
patient has no token, quarantine that record with `TOKEN_MISSING`. Never drop it silently. The rest of
the unit continues, and the checkpoint can move once the quarantine record is saved.

F-05 extends this quarantine to other reasons and to full tables. It defines the full record, its
history, and when each reason is tried again. This section covers `TOKEN_MISSING`.

| Stored | Not stored |
|---|---|
| Source table and primary key | EHR-ID |
| Latest rejected change version and operation | Row values, plaintext or encrypted |
| `isDeleted` | |
| Reason code, first failure time, retry count, last retry time, status | |

The agent cannot decrypt its own output, so a stored copy could not be used for a retry.

Retry:
1. Retry only after a patient synchronisation has succeeded since the last attempt.
2. Read the **current** row from the source, in a snapshot. Keep the rejected change version and
   operation in the metadata. If the row has gone, record a DELETE.
3. Limits are configurable. Above the limit, raise `QUARANTINE_LIMIT_EXCEEDED` and keep the record
   for investigation and controlled recovery.

   The table is reported as failed in that run only. Its checkpoint still moves.

There is one open record for each table and key. If a later change to the key is also rejected, the
record moves to that version and keeps its first failure time. If it is accepted, the record is closed.

If the rejected row has `isDeleted = true`, a deletion record is also committed (F-05, FR-10), so
that an earlier version does not still appear active.

A physical delete has no row and so needs no token. It is not quarantined. An empty patient
reference names no patient, so it is passed on and the column rules (F-05) decide.

Plaintext `patient_id` may be kept in the state store, as a page position or quarantine key, and in the
token registry (F-06). It must not appear in logs, alerts or metrics.

### FR-14: Expired position
If a checkpoint is older than the oldest valid version:

1. Stop that table with `POSITION_EXPIRED` and raise a structured alert.
2. Keep the last checkpoint.
3. Do not reload automatically. A full resynchronisation needs authorised approval.
4. Replace the checkpoint only after the approved resynchronisation is committed.

The table's dependents are blocked. Independent tables continue. Monitoring should warn before a
checkpoint expires (section 11).

### FR-15: One writer per table
Only one worker may process a table and move its checkpoint. Use a lock or lease per table that
records its owner. A checkpoint update states the value it expects to replace, and is refused with
`CHECKPOINT_CONFLICT` if that has changed. A worker that cannot get the lock waits or exits with the
same code. It never processes the table anyway.

### FR-16: Replacing a full extraction
Stage the whole table, validate it, then publish it in one step. Keep the previous output until
then. If anything fails, report `FULL_EXTRACTION_FAILED` and publish nothing. A row that fails validation
is not such a failure: the valid rows are published without it (F-05, FR-08).

## 3. Non-functional requirements
| ID | Requirement |
|---|---|
| NFR-01 Integrity | No change in a valid range is silently skipped. Checkpoints describe committed work only. Row values match the unit's snapshot. Retries are safe |
| NFR-02 Reliability | Interrupted work resumes. A failed unit does not damage committed data. Independent tables continue; dependents are blocked. A critical token failure stops every table (F-06, FR-07) |
| NFR-03 Performance | Key-based paging, configurable limits, and units of at most 15 minutes |
| NFR-04 Privacy | No EHR-ID, other PII or row values in metadata, state, quarantine, logs or alerts. Quarantine has the same access control and retention as the source data |
| NFR-05 Audit | Record each table's extraction in each run, as below |

Audit record: execution ID, table, mode, starting and ending change versions, record count, counts of
inserts, updates, physical deletes, logical deletions, quarantined records (also by reason), released
records and deletion records, start and end times,
configuration version, checkpoint outcome and final status.

## 4. Configuration
No second schema definition is added. `mode`, `key`, `depends_on`, types and nullability stay in
`classification.yaml`, as F-03 defines them.

`config/source.yaml`:

```yaml
extraction:
  batch_rows: 100000
  max_parallel: 4
  max_batch_duration_minutes: 15
  window:
    start: "22:00"
    end: "04:00"                     # the next day
    timezone: Asia/Kolkata           # IANA name
  token_retry:
    max_attempts: 5
    retry_after_minutes: 30
```

`config/classification.yaml`:

```yaml
logical_delete_column: isDeleted     # the name is not hard-coded
tables:
  patient:
    columns:
      isDeleted: {type: boolean, nullable: false, class: operational, action: keep}   # on all 8 tables
```

The loader must reject a table that does not list the logical-delete column as a non-null `boolean`
with action `keep`. If any table has a `patient_key` column, exactly one table must have a `tokenise`
column. The others must depend on it and use `change_tracking`. Moving the checkpoint after the commit is a fixed rule, not a setting.

### Tables
From `classification.yaml`, version 3. No configured table has a composite key today.

| Table | Mode | Key | Depends on |
|---|---|---|---|
| `time_zone` | full | `zone_id` | |
| `symptom_definition` | full | `symptom_id` | |
| `provider` | full | `provider_id` | |
| `patient` | change_tracking | `patient_id` | |
| `patient_provider_assignment` | change_tracking | `assignment_id` | `patient`, `provider` |
| `wearable_device` | change_tracking | `device_id` | |
| `device_assignment` | change_tracking | `assignment_id` | `patient`, `wearable_device` |
| `symptom_observation` | change_tracking | `observation_id` | `patient`, `symptom_definition` |

## 5. Edge cases
| ID | Scenario | Expected behaviour |
|---|---|---|
| EC-01 | A record changes during the initial load | The starting position was saved first, so the next pass returns the change |
| EC-02 | Several updates to one key | Extract the latest state only |
| EC-03 | Insert then delete before extraction | Accept the net change; do not expect the row's history |
| EC-04 | Patient and child created together | The child waits for patient tokens. If the child was read after a later patient insert, quarantine it |
| EC-05 | Tables progress at different rates | Independent checkpoints |
| EC-06 | Crash after commit, before state is saved | Replay the unit; writes are idempotent |
| EC-07 | `isDeleted` becomes `true` | Extract as an UPDATE and keep the record |
| EC-08 | Primary key value modified | Not supported; keys are immutable |
| EC-09 | A row changes while a unit is reading | The snapshot is unaffected; the next pass returns the change |
| EC-10 | Window closes during a unit | Start no new units; the active one finishes or stops safely at its limit |
| EC-11 | Batch and concurrency limits reached | Enforce both, and dependencies first |
| EC-12 | Patient token unavailable | Quarantine with `TOKEN_MISSING` and retry |
| EC-13 | Checkpoint expires | Stop the table; require an approved resynchronisation |
| EC-14 | Two workers take the same table | One owner; the other waits or exits |
| EC-15 | Several prerequisites | Wait for all of them |
| EC-16 | Logically deleted before first extraction | Extract with `isDeleted = true`; never present it as active |
| EC-17 | Full extraction fails midway | Keep the previous output; publish nothing |
| EC-18 | Snapshot fails or deadlocks | Retry the whole unit, not the statement |
| EC-19 | Physical DELETE reported | Keep the key and operation; pass it on and continue |
| EC-20 | Checkpoint update conflicts | Refuse the stale update and recover from the last checkpoint |

## 6. Error handling
| Code | Meaning | Action |
|---|---|---|
| `CONNECTION_FAILED` (F-02) | Source connection failed | Retry the unit |
| `CT_NOT_ENABLED` (F-02) | Change Tracking is off, or its permission is missing | Stop the table and alert |
| `POSITION_EXPIRED` (F-02) | Position is no longer valid | Stop the table; require an approved resynchronisation |
| `NO_KEY` (F-02) | Table has no usable primary key | Stop the table |
| `CONFIG_INVALID` (F-03) | Configuration is invalid | Do not start the run |
| `DEPENDENCY_FAILED` (F-03) | A prerequisite failed or is blocked | Block the table |
| `SCHEMA_CHANGED_DURING_RUN` (F-03) | Schema changed before the commit | Discard staged output; block dependents |
| `DEPENDENCY_NOT_READY` | A prerequisite has not finished | Wait; resume in the next window if necessary |
| `SNAPSHOT_TRANSACTION_FAILED` | Snapshot could not be started or was lost | Retry the unit; if snapshot isolation is off, stop |
| `SNAPSHOT_CONFLICT` | Snapshot conflict reported | Retry the unit |
| `DEADLOCK_DETECTED` | SQL Server chose the session as a deadlock victim | Retry the unit |
| `PAGINATION_FAILED` | A page repeats a key, is too large or does not advance. Text order is not checked, because the source decides it | Retry the unit |
| `BATCH_TIMEOUT` | Unit reached its time limit | Discard uncommitted work; resume later |
| `TOKEN_MISSING` | Patient token unavailable | Quarantine the record and retry |
| `QUARANTINE_LIMIT_EXCEEDED` | Token retry limit exceeded | Terminal error; keep the record |
| `OUTPUT_COMMIT_FAILED` | Output could not be committed | Do not move the checkpoint |
| `FULL_EXTRACTION_FAILED` | Full extraction did not finish | Keep the previous output |
| `CHECKPOINT_CONFLICT` | Competing or stale checkpoint update | Refuse it and recover |
| `STATE_FAILED` | Saved state could not be read or written | Stop the table; do not start again from nothing |
| `TOKEN_LOOKUP_FAILED` | The token service is unavailable | Stop the table |
| `VALIDATION_ENGINE_ERROR`, `IDENTITY_CHECK_FAILED` (F-05) | Rows could not be checked | Stop the table; accept nothing from the unit |
| `UNEXPECTED_ERROR` | Any other failure. Its text is not kept, because it could hold row values | Stop the table |

Other F-02 codes keep their meaning. Retries follow F-02: 3 attempts, waiting 2 s then 4 s.

Each error records the execution ID, table, code, message, change version where relevant,
configuration version, time, retry count and recovery status. It never holds row values, EHR-ID or
driver text.

## 7. Technical requirements

### Source database (set up by its owner)
- Change Tracking enabled on the five change-tracked tables, with enough retention for expected delays.
- Snapshot isolation enabled.
- `isDeleted` on all eight tables.
- A read-only account with SELECT and VIEW CHANGE TRACKING. F-02 refuses an account that can write.

### Contracts
F-04 defines these as protocols in `agent/core/interfaces.py`: `Output`, `StateStore` and `PatientTokens`.

| Contract | Must provide |
|---|---|
| Output | Stage a unit, validate it, commit it idempotently, publish a full table in one step, discard staged work |
| State | Read and conditionally replace a checkpoint; save pass progress; take and release a table lock; save and read quarantine records; save audit records. F-05 adds history, patient holds and accepted keys |
| Tokens | Report whether patient synchronisation is complete, and whether a given `patient_id` has a token. F-06 adds issuing tokens, reading them and counts |

`Tokeniser.token_for()` takes an EHR-ID, but dependent rows hold only `patient_id`. F-06 must
therefore provide a lookup by `patient_id`. It does, through the patient link in its registry.

## 8. Dependencies on other features
| Feature | Needed from it |
|---|---|
| F-01 Configuration | The new settings in section 4 |
| F-02 Connector | Snapshot units, paged changes and change versions (section 15) |
| F-03 Schema validation | `check_schema()` before extraction and `recheck_schema()` before each commit |
| F-06 Tokens | Saved patient tokens and lookup by `patient_id` |
| F-09 Output | The output contract |
| F-11 State | The state contract |

## 9. Acceptance criteria
"In contract" means F-04 proves its part with the in-memory version, and the feature that builds the
real one must prove the rest.

| ID | Criterion | Proved by |
|---|---|---|
| AC-01 | A full table is extracted completely and published only after success | F-04; publishing in contract |
| AC-02 | Changes made during the initial load are captured by the next pass, without gaps | F-04 |
| AC-03 | Every net change after the checkpoint is captured | F-04 |
| AC-04 | A row whose `isDeleted` becomes `true` is extracted with the flag and not deleted | F-04 |
| AC-05 | A physical delete keeps its key and operation, and is passed on | F-04 |
| AC-06 | A record whose patient has no token is quarantined and not processed until the token exists | F-04; storage in contract |
| AC-07 | The checkpoint moves only after the output is committed | F-04 |
| AC-08 | After a crash between commit and checkpoint, replay has no duplicate effect | In contract |
| AC-09 | An expired checkpoint stops the table until a resynchronisation is approved | F-04 |
| AC-10 | Change metadata and row values in a unit come from one snapshot | F-04 |
| AC-11 | Large tables are read by key-based paging, without `OFFSET` | F-04 |
| AC-12 | When the window closes, no unit starts and the active one ends within its limit | F-04 |
| AC-13 | `max_parallel` is respected and dependencies are enforced | F-04 |
| AC-14 | Of two workers on one table, only one can move the checkpoint | In contract |
| AC-15 | A quarantined record is retried when the token exists and keeps the change metadata of its latest rejected version | F-04; storage in contract |
| AC-16 | A failed full extraction leaves the previous output in place | F-04; publishing in contract |
| AC-17 | Each extraction records its range, counts, status, configuration version and checkpoint outcome | F-04; storage in contract |

Snapshot, paging and Change Tracking behaviour also need integration tests against SQL Server.

## 10. Exit codes
Codes 0 to 3 agree with `check-schema`.

| Code | Meaning |
|---|---|
| `0` | Success; there may be warnings or quarantined records |
| `1` | A table failed or was blocked |
| `2` | Source connection or change retrieval failed |
| `3` | Configuration or dependency definition is invalid |
| `4` | A checkpoint expired and needs an approved resynchronisation |
| `5` | Output commit or recovery failed |

If several apply, the order is 3, 5, 4, 2, 1. A table left `INCOMPLETE` by the window does not change the
code, but `BATCH_TIMEOUT` gives `1`. A successful independent table must not hide a failed required one.

## 11. Monitoring
Per table: last successful extraction, checkpoint, oldest valid version, version lag, extraction
duration, and full extraction status. Counts: records, inserts, updates, physical deletes, logical
deletions, quarantined records, token retries, batch timeouts, checkpoint conflicts, and failed and
blocked tables.

Warn when a checkpoint is close to expiring. F-04 produces these values. Delivering them is not
assigned to a feature.

## 12. Decisions
| Topic | Decision |
|---|---|
| Change semantics | Latest net state, not event history |
| Initial load handoff | Save the starting position before the load |
| Checkpoints | One per table, moved only after commit, one writer |
| Snapshot | One per unit; one for the whole of a full table |
| Pagination | By key, never `OFFSET`; keys are immutable |
| Logical deletion | `isDeleted` on all eight tables, required before the build |
| Physical deletion | Passed on as DELETE, separately from logical deletion |
| Window | 22:00 to 04:00, `Asia/Kolkata` |
| Plaintext `patient_id` | In the state store and the token registry (F-06) only |
| Missing token | Quarantine keys and metadata only; re-read the row on retry |
| Expired position | Stop; an approved resynchronisation is required |
| Limits | Configurable `batch_rows` and `max_parallel`; 15 minutes per unit |
| Window closes | No new units; the active one finishes or stops safely |
| Full table replacement | Stage, validate, publish |
| Scope | F-04 builds the engine and contracts; F-06, F-09 and F-11 build the real services |

## 13. Open questions
| # | Question | Needed before |
|---|---|---|
| 1 | Does the 15-minute limit cover source reads only, or also staging, validation and commit? Source reads for now | Production use |
| 2 | Who approves a full resynchronisation, and how is approval given to the agent? | F-11 |
| 3 | How long are quarantine records kept, and who can read them? | F-11 |
| 4 | What Change Tracking retention is set, and when should monitoring warn? | Production use |
| 5 | Will the source default for `isDeleted` be `false`? F-03 does not check defaults | The source change |

## 14. Summary
Committed progress is recoverable, no change in a valid Change Tracking range is silently skipped, and
logical deletion and patient dependencies are preserved throughout.

## 15. Where it is built
| File | Contents |
|---|---|
| `agent/core/interfaces.py` | Snapshot, output, state and token contracts |
| `agent/connectors/sqlserver.py` | Snapshot reads |
| `agent/core/pipeline.py` | One table: units, passes, retry, quarantine, audit |
| `agent/core/schedule.py` | One run: window, dependencies, concurrency, alerts, exit code |
| `agent/config/loader.py` | The settings in section 4 |
| `tests/fakes.py` | In-memory source, output, state and tokens |

Left for F-06, F-09 and F-11: the real services, and connecting `run_extraction()` to `agent run`.
Column rules run in the pipeline before anything is staged (F-05). Encryption and the leak scan must
sit between that and any file.

## 16. Corrections to the supplied specification
1. `patient` is keyed by `patient_id`, not `ehr_id`. Examples were changed, which also keeps EHR-ID out
   of metadata.
2. Quarantine no longer stores EHR-ID or the original data, because the project does not write them
   to disk in plaintext. Retries read the current row again.
3. `mode`, `key`, `depends_on` and the integer `version` are kept, instead of `extraction_mode`,
   `primary_key`, `dependencies` and `"1.2"`. Extraction settings stay in `source.yaml`.
4. The sample limits (`batch_rows` 50000, `max_parallel` 3, window 02:00 to 06:00) were
   illustrative. The current values are kept.
5. `checkpoint.strategy` and `advance_after_commit` are not settings, because the rules are fixed.
6. The per-table `logical_delete` block became one `logical_delete_column`, because every table
   must have the column.
7. Existing error codes are used instead of `SOURCE_CONNECTION_FAILED` (`CONNECTION_FAILED`),
   `CHANGE_TRACKING_DISABLED` (`CT_NOT_ENABLED`), `CHANGE_TRACKING_VERSION_EXPIRED`
   (`POSITION_EXPIRED`) and `PRIMARY_KEY_INVALID` (`NO_KEY`).
8. A table waiting for its prerequisites (`DEPENDENCY_NOT_READY`) is separated from a record without a
   token (`TOKEN_MISSING`).
9. The snapshot covers a unit, not the whole initial load. FR-08 explains why no change is lost.
10. A full table is one unit in one snapshot. It restarts rather than resumes.
11. Added: `recheck_schema()` before each commit, as F-03 requires.
12. Added: `source_operation` is empty for initial and full reads, and physical deletes are not
    quarantined. The supplied text did not cover these.
13. Section 13 of the supplied text: items 1 to 4 are settled here, except the `isDeleted` default.
    Item 5 is assigned to F-09 and F-11. The rest are open questions.
14. Changed by F-05, with approval: a quarantine record follows the latest rejected version (FR-13), and
    a full table is published without its rejected rows (FR-16).
