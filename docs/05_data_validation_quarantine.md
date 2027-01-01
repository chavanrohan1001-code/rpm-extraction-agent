# F-05: Data validation and quarantine

**Status:** Built in the extraction engine and tested with in-memory services. `agent run` waits for F-06, F-09 and F-11.
**Priority:** Critical

Source: F-05 Data Validation and Quarantine requirements, as supplied, with the corrections listed
in section 14. Acceptance criteria have the same numbers as in the supplied text.

## 1. Problem statement
Invalid, inconsistent or duplicate source records must not reach clinical output. The agent must
find them, record why each was rejected, and process them again once the cause is corrected.

- An invalid patient must hold back that patient's dependent records.
- An invalid clinical record must not hold back the patient or any other record.
- No record is silently discarded.

### Scope
| Part | Built by |
|---|---|
| Checking row values, choosing the reason code | F-05 |
| Deciding when to quarantine, hold, retry and release | F-05, extending F-04 |
| Validation settings in the YAML and their checks | F-05, in the F-01 loader |
| Saving quarantine records, history and accepted keys | F-11, through the state contract |
| The protected EHR-ID registry | F-11 for storage, F-07 for the HMAC key, through the identity contract |
| Patient tokens | F-06 |
| Leak scan | F-08. F-05 supplies the reason code and the quarantine |
| Writing deletion records (FR-10) | F-09 |

F-05 tests use in-memory versions of the contracts, as F-04 does.

### Difference from F-03
F-03 checks that the source table has the approved structure. F-05 checks the values in each row.
A `severity` column that is no longer an integer fails the table in F-03. A severity of 15 is one
rejected row in F-05.

### Terms
| Term | Meaning |
|---|---|
| Reject | Refuse one version of one record, with one reason code |
| Quarantine record | The saved keys and metadata of a rejected record. It holds no row values |
| Patient table | The table with a `tokenise` column |
| Dependent table | Any other table with a `patient_key` column |
| Hold | An open quarantine record of a patient. It stops that patient's dependent records |
| Deletion record | A key, change version and `isDeleted = true`, with no other values (FR-10) |

## 2. Functional requirements

### FR-01: Rules come from the YAML
`config/classification.yaml` is the only source of rules. The agent applies every configured rule
and invents none. A rule that is unknown, or that cannot be applied to its column, fails with
`CONFIG_INVALID` before the source is read. It is never skipped.

| Category | How it is configured |
|---|---|
| Data type | `type` |
| Nullability | `nullable` |
| Required value | `rules.required` |
| Format | `rules.regex` |
| Range | `rules.min`, `rules.max` |
| Uniqueness | `rules.unique`, on the `tokenise` column only |
| Reference | `rules.references` (new) |
| Business rules | None is wanted (section 11). A later one needs a change to this document |
| Leak scan | F-08 |

Rule changes go through a pull request, like any other change to this file.

### FR-02: Types and nullability
Every listed column is checked, including those that are later dropped or encrypted. Values are
never converted. No conversion rule exists today.

| YAML type | Accepted value |
|---|---|
| `boolean` | True or false. `1` and `"yes"` are rejected |
| `tinyint`, `short`, `integer`, `long` | A whole number within the type's range. Not a boolean, a decimal or text |
| `decimal(p,s)` | A finite decimal that fits the precision and scale |
| `float`, `double` | A finite number |
| `string(n)`, `unicode_string(n)` | Text no longer than `n`. No limit for `max` |
| `fixed_string(n)`, `fixed_unicode_string(n)` | Text no longer than `n` |
| `date`, `time(n)` | A date without a time; a time |
| `datetime(n)` | A date and time without an offset |
| `datetime_offset(n)` | A date and time with an offset. No configured column uses this type, and the connector's reading of it is not yet tested |
| `rowversion` | 8 bytes |

An empty value (null) is rejected if `nullable` is `false`. SQL Server already enforces most of these
checks. They remain because the value also passes through a driver, and other engines are planned.

### FR-03: Column rules
- `required`: rejects null, and text that is empty or only spaces.
- `regex`: the **whole** value must match, using ASCII character classes. Otherwise a trailing line
  break, or a digit from another script, would pass `^EHR\d{7}$`.
- `min` and `max`: inclusive. Allowed on numeric types only.
- `references`: the value must be the key of an accepted record in the named table (FR-07). The match is
  exact. SQL Server may treat `dev1` and `DEV1` as equal, but the agent rejects the second.
- Other rules ignore a null value. Only `required` and `nullable` decide whether it is allowed.

### FR-04: One reason code per rejected record
A rejected record has exactly one primary reason code.

1. Check types and nullability first, in YAML column order. Other rules need a usable value. A failure is
   `VALIDATION_FAILED`, unless the value is null and the column's `required` rule names a reason.
2. Apply the remaining checks in the order given by `reason_order`.
3. Stop at the first failure and use its code. Two columns with the same code need no further order.

A later attempt can give a different code, because the first cause may be corrected before the
second is found. The history keeps both (FR-09).

Default order, with the reason codes:

| # | Code | Meaning | Applies to |
|---|---|---|---|
| 1 | `EHR_MISSING` | The EHR-ID is missing | Patient table |
| 2 | `EHR_FORMAT` | The EHR-ID has the wrong format | Patient table |
| 3 | `EHR_DUPLICATE` | The EHR-ID belongs to another patient | Patient table |
| 4 | `IDENTITY_CONFLICT` | The patient already has a different EHR-ID | Patient table |
| 5 | `PATIENT_HELD` | The patient is in quarantine | Dependent tables |
| 6 | `TOKEN_MISSING` | The patient has no token | Dependent tables |
| 7 | `SEVERITY_RANGE` | Severity is outside the approved range | Where the YAML names it |
| 8 | `TIMEZONE_MISSING` | The time zone is missing | Where the YAML names it |
| 9 | `REFERENCE_NOT_FOUND` | A referenced record has not been accepted | Columns with `references` |
| 10 | `VALIDATION_FAILED` | A rule without a more specific code failed | Any table |
| 11 | `LEAK_SCAN_HIT` | The leak scan found sensitive data | Clinical output (F-08) |

`DUPLICATE_RECORD` is reserved and never raised. Primary keys prevent duplicate records, and F-04
reports a key repeated within a page as `PAGINATION_FAILED`.

### FR-05: EHR-ID uniqueness
Every patient must have a unique EHR-ID. The source database's own constraint, if it has one, is a
further safeguard. The agent cannot create or check it.

For each patient row that has passed the earlier checks:

1. Normalise the EHR-ID (section 12, question 2). The source value is not changed.
2. Calculate the lookup key of the organisation and the normalised EHR-ID (F-06, FR-08).
3. Look up the result and the patient in the registry.
4. Decide:

| Registry holds | Result |
|---|---|
| Neither the EHR-ID nor the patient | Register them together. Accept |
| This EHR-ID for this patient | Accept |
| This EHR-ID for another patient | Reject with `EHR_DUPLICATE` |
| Another EHR-ID for this patient, and the new one is unused | Reject with `IDENTITY_CONFLICT` |

- The registry stores the HMAC and the `patient_id`, never the EHR-ID.
- It is separate for each source. One patient may be in two sources of an organisation, and then has
  one token (F-06).
- Registration is atomic. If two patients present the same EHR-ID at once, one succeeds and
  the other gets `EHR_DUPLICATE`.
- Register only after every other check on the row has passed, and before the unit is committed. If the
  commit fails, the repeated unit finds its own registration and continues.
- The first patient is unaffected by a duplicate: nothing is held, deleted or withdrawn.
- An EHR-ID is never moved to another patient or released automatically, even when its patient is
  deleted.
- "First" means first processed. In an initial load, that is the lowest patient key, because rows
  are read in key order.
- If the registry or key is unavailable, stop the table with `IDENTITY_CHECK_FAILED`. Never accept
  an unchecked patient.

An `IDENTITY_CONFLICT` clears in two ways: the source returns to the registered EHR-ID, or an authorised person
approves the change. After approval both EHR-IDs stay reserved for that patient. F-05 provides no way to
approve, so until one is specified the record stays open and the patient stays held.

The key and the calculation stay behind the identity contract. `agent/core` never sees the key.

### FR-06: Holding a patient
If a patient row is rejected for any reason, the patient is held.

- The open quarantine record **is** the hold. There is no second list that could disagree with it.
- Every row in a dependent table that names a held patient is rejected with `PATIENT_HELD`, even if
  the row itself is valid.
- Today these tables are `patient_provider_assignment`, `device_assignment` and
  `symptom_observation`. `patient_note` is a column of the last one, so clinical notes are held too.
- `wearable_device` names no patient, so it is not held. The patient's `device_assignment` rows are.
- Output accepted before the hold stays. The hold stops new versions only.
- A held patient does not fail the patient table. Other patients and their records continue.
- `patient` is processed before its dependent tables, so its holds are saved before they are read.
- Do not create a token for a rejected patient version (F-06).

If a held patient is physically deleted, the DELETE is passed on as in F-04, but the hold stays open
for manual review. Deleting a row does not make its earlier identity problem valid.

### FR-07: Rejecting a single record
If the patient is valid and one dependent row is not, only that row is quarantined.

| Observation | Severity | Result |
|---|---|---|
| 101 | 5 | Accepted |
| 102 | 15 | Quarantined with `SEVERITY_RANGE` |
| 103 | 7 | Accepted |

For `references`, the state store keeps the keys of accepted records of each referenced table.

- Add keys after the commit and before progress is saved. Replace the whole set when a full
  table is published. Remove a key after a physical delete.
- A logically deleted record still exists, so a reference to it is valid.
- A parent whose newer version is in quarantine still counts if an earlier version was accepted.
- If the keys of a referenced table were not recorded since its initial load, stop the dependent table with `STATE_FAILED`. Do
  not reject all of its rows. This can happen when `references` is added after a table was loaded.

### FR-08: Full tables
A bad row in `time_zone`, `symptom_definition` or `provider` does not stop the table.

- Publish the valid rows in one step, as in F-04, then save the quarantine records.
- Every run reads the whole table again, so every row is checked again. There is no separate retry.
  Each check is added to the history, but only the first rejection raises an alert.
- If saving the quarantine fails after the table was published, the code is `STATE_FAILED`, not
  `FULL_EXTRACTION_FAILED`, because the previous output has been replaced.
- Close an open record when its row is accepted or is no longer in the source.
- A rejected row is absent from the new output, even if the previous output had it. Rows that refer
  to it get `REFERENCE_NOT_FOUND` if that rule is configured.
- An unexpected failure still publishes nothing (`FULL_EXTRACTION_FAILED`).

### FR-09: Quarantine record and history
| Stored | Not stored |
|---|---|
| Source ID, table and primary key | Row values, plaintext or encrypted |
| `patient_id`, where the row has one | EHR-ID, or its HMAC |
| Primary reason code | The rejected value, or the pattern or limit it failed |
| Latest rejected change version and source operation | |
| `isDeleted` | |
| First failure, last validation and last retry times | |
| Execution ID, YAML version and SHA-256 of the last validation | |
| Status, retry count and review flag | |

There is one open record for each table and key. When a newer version is also rejected, the record
moves to that version and reason, and keeps its first failure time.

Every attempt on a quarantined record is added to its history: change version, reason code or
acceptance, time, execution ID and YAML version. History is never rewritten or deleted by the agent.

**Consequence of storing no values:** a reviewer must look at the source row. If it has since changed
or been deleted, the rejected values cannot be recovered. This was accepted (section 14, item 1).

### FR-10: Logical deletion
A row with `isDeleted = true` is validated like any other. The flag alone never causes a rejection, and
never deletes anything.

If such a row in a change-tracked table is rejected, for any reason:

1. Quarantine it as usual.
2. Commit a deletion record: its key, change version and `isDeleted = true`, with no other value.
   Do this when the version is first rejected, not on a retry. A later deletion arrives as a new change.

Without step 2, an earlier accepted version would still appear active. The deletion record becomes
the current version, so F-09 must accept a record that has no row and is not a physical DELETE. If the
row is accepted later at the same version, it replaces the deletion record.

If the `isDeleted` value itself is unusable, commit no deletion record. Full tables need none, because
the rejected row is already absent from the new output.

### FR-11: Retry and release
The agent reads the **current** source row again in a snapshot, as in F-04. All checks are repeated.

| Reason | Checked again when |
|---|---|
| `EHR_*`, `SEVERITY_RANGE`, `TIMEZONE_MISSING`, `VALIDATION_FAILED`, `LEAK_SCAN_HIT` | The source row has a newer change version, or the SHA-256 of `classification.yaml` has changed |
| `IDENTITY_CONFLICT` | As above, or the change is approved, once that is possible |
| `PATIENT_HELD` | Every run, once the patient is no longer held. No retry limit |
| `REFERENCE_NOT_FOUND` | Every run. No retry limit |
| `TOKEN_MISSING` | As in F-04 FR-13, with `token_retry` and its limit |

- A corrected source row arrives as a normal change, with a newer version. No separate
  command is needed. Corrections are made in the source, never in quarantine.
- Correcting a patient does not make its dependent rows valid. Each is checked again and may get a
  new reason.
- Release order follows `depends_on`: the patient, then its token, then dependent tables.
- Within a unit, release in order of `event_time` and then key. Rows without an event time come last.
  Units follow key order. The order cannot affect the result, because the
  highest version of a key is current.
- If the row of a dependent record has gone, record a DELETE and close the record, as in F-04.
- A release can be repeated safely. The same key and version replaces the earlier write.

The supplied lifecycle maps to the statuses F-04 already has:

| Lifecycle | Stored as |
|---|---|
| Rejected | Not stored. It lasts only until the record is saved |
| Quarantined | `OPEN`, or `LIMIT_EXCEEDED` for the token retry limit |
| Corrected, revalidated | An entry in the history |
| Released | `RESOLVED` |

### FR-12: Older versions
- A record is identified by table, key and change version, as in F-04. The highest version is
  current, so an older version cannot replace a newer one.
- When a newer version of a quarantined key is accepted, close the quarantine record.
- Release a record under its latest rejected version, never its first one. Otherwise it could sort
  behind its own deletion record.
- Saved quarantine records never move to an older version.

### FR-13: Retention review
When a record has been open for `review_after_days` (90) since its first failure:

1. Set its review flag and raise one `RETENTION_REVIEW_REQUIRED` alert.
2. Keep the record and keep retrying it as before.
3. The record stays open until it is accepted. F-05 provides no way to record a reviewer's decision.
   When one is specified, save the decision and its history.

The flag is not a reason code. Nothing is ever purged automatically. Full tables are included.

### FR-14: Order of work
For a change-tracked unit:

1. Read the rows in a snapshot, then close it.
2. Validate, and split the rows into accepted and rejected.
3. Stage, check and commit the accepted rows and the deletion records.
4. Save the quarantine records, their history and the accepted keys.
5. Save progress or the checkpoint.

A crash before step 5 repeats the unit, so no rejected record is lost. Validation must finish
before anything is staged. The leak scan runs between staging and commit, and F-08 must
report the keys it rejects so that F-05 can quarantine them.

## 3. Configuration

`config/classification.yaml`, version 4. An extract with only the changed columns:

```yaml
version: 4
reason_order:                        # new
  - EHR_MISSING
  - EHR_FORMAT
  - EHR_DUPLICATE
  - IDENTITY_CONFLICT
  - PATIENT_HELD
  - TOKEN_MISSING
  - SEVERITY_RANGE
  - TIMEZONE_MISSING
  - REFERENCE_NOT_FOUND
  - VALIDATION_FAILED
  - LEAK_SCAN_HIT
tables:
  patient:
    columns:
      ehr_id:
        type: string(20)
        nullable: true
        class: linkable
        action: tokenise
        rules:
          required: true
          regex: '^EHR\d{7}$'
          unique: true
          reasons: {required: EHR_MISSING, regex: EHR_FORMAT}              # new
  symptom_observation:
    event_time: event_time_utc       # new, optional; used for release order only
    columns:
      symptom_id:
        type: integer
        nullable: false
        class: clinical
        action: keep
        rules: {references: symptom_definition}                            # new
      severity:
        type: integer
        nullable: true
        class: clinical
        action: keep
        rules: {required: true, min: 1, max: 10, reasons: {range: SEVERITY_RANGE}}
      iana_time_zone:
        type: string(40)
        nullable: true
        class: clinical
        action: keep
        rules: {required: true, reasons: {required: TIMEZONE_MISSING}}
```

Approved rules to add in the same version:

| Table | Column | Rule |
|---|---|---|
| `patient_provider_assignment` | `patient_id` | `required: true` |
| `patient_provider_assignment` | `provider_id` | `references: provider` |
| `device_assignment` | `patient_id` | `required: true` |
| `device_assignment` | `device_id` | `references: wearable_device` |
| `symptom_observation` | `symptom_id` | `references: symptom_definition` |

`provider_id` and `device_id` may still be empty, because `references` ignores null. An empty
`patient_id` gives `VALIDATION_FAILED`. `patient.zone_id` has no reference check, so `patient` does not need to
depend on `time_zone`.

`reasons` maps `required`, `regex` or `range` to a code. Without it the code is `VALIDATION_FAILED`.
A rule may use only `EHR_MISSING`, `EHR_FORMAT`, `SEVERITY_RANGE`, `TIMEZONE_MISSING` or
`VALIDATION_FAILED`. The other codes are fixed by the kind of check, because they decide when a record is
tried again. This keeps column names out of the code.

`config/source.yaml`:

```yaml
quarantine:
  review_after_days: 90
```

The loader must reject:

| Problem | Reason |
|---|---|
| `reason_order` is missing a code, repeats one or has an unknown one | The order must be complete |
| `reasons` names a code that a rule may not use, or a rule the column does not have | It would never apply, or would change the retry |
| `unique` on a column other than the `tokenise` column | No check exists for it |
| A `tokenise` column without both `required` and `unique` | Every patient needs a unique EHR-ID |
| `regex` on a column that is not text; `min` or `max` on one that is not numeric; `min` above `max` | The rule cannot be applied |
| `references` to a table that is unlisted, is not in `depends_on`, or has a composite key | The parent might not be ready |
| `references` where the column type differs from the parent's key type | Values could not be compared |
| `event_time` that is not a listed `datetime` or `datetime_offset` column | It could not give an order |
| A patient table whose key is not exactly its `patient_key` column | Holds are looked up by `patient_id` |

Limits and patterns are the approved ones already in the file. Changing them needs the data or
clinical owner.

## 4. Contracts
Defined in `agent/core/interfaces.py`.

| Contract | Change |
|---|---|
| `IdentityRegistry` (new) | `check()` looks up a batch of patients. `register()` registers them atomically, and can still report a conflict. Both return only the patients that conflict, with `EHR_DUPLICATE` or `IDENTITY_CONFLICT` |
| `StateStore` | `save_quarantine()` saves records and history in one step; `held_patients()`; `replace_accepted()`, `update_accepted()` and `accepted()` for the keys of referenced tables |
| `ValidationAttempt` (new) | One history entry: a reason code, `ACCEPTED` or `DELETED` |
| `QuarantineRecord` | The fields in FR-09 |
| `ExtractionAudit` | Add counts by reason code, released records and deletion records |
| `Output` | Accept a deletion record: no row, `is_deleted` true, and an operation other than DELETE |

State holds `patient_id` in plaintext, as F-04 allows. It must be encrypted at rest and its access restricted.
F-11 provides this.

## 5. Security and privacy
- No row value, EHR-ID, HMAC, `patient_id` or key appears in a log, alert, metric or exception.
- An alert may give the table, reason code and count. It never gives the record's key.
- Contract objects leave keys and `patient_id` out of their `repr`, as in F-04.
- Quarantine is separate from clinical output, encrypted at rest and in transit, with restricted access.
- An unknown exception becomes a bare code, because its text can hold row values.

## 6. Error handling
These stop a table. They are not reason codes, and the rows concerned are neither accepted nor rejected.

| Code | Meaning | Action |
|---|---|---|
| `VALIDATION_ENGINE_ERROR` (new) | Validation itself failed | Discard the unit and stop the table. Do not move the checkpoint |
| `IDENTITY_CHECK_FAILED` (new) | The EHR-ID registry or its key is unavailable | The same |
| `TOKEN_LOOKUP_FAILED` (F-04) | The token service is unavailable | The same |
| `STATE_FAILED` (F-04) | Quarantine, history or accepted keys could not be read or saved | Stop the table. The unit is repeated |
| `CONFIG_INVALID` (F-03) | A rule is unknown or unusable | Do not start the run |

Alerts that do not fail the table, both `MEDIUM`:

| Code | Raised |
|---|---|
| `RECORDS_QUARANTINED` (new) | Once per table and run in which records were newly rejected, with counts by reason |
| `RETENTION_REVIEW_REQUIRED` (new) | Once when records reach the review age |

Exit codes are unchanged from F-04. Quarantined records alone give `0`. The two new errors give `1`, and
`STATE_FAILED` gives `5`.

## 7. Edge cases
| ID | Scenario | Expected behaviour |
|---|---|---|
| EC-01 | A new patient has an EHR-ID already in use | Quarantine the new patient. The first is unaffected |
| EC-02 | Two patients with one EHR-ID are registered at once | One is accepted, the other gets `EHR_DUPLICATE` |
| EC-03 | An accepted patient's EHR-ID changes to an unused one | `IDENTITY_CONFLICT`; hold until approved |
| EC-04 | An accepted patient's EHR-ID changes to another patient's | `EHR_DUPLICATE`, which comes first in the order |
| EC-05 | An accepted patient's EHR-ID becomes empty | `EHR_MISSING`; the patient is held and earlier output stays |
| EC-06 | A dependent row is invalid and its patient is held | `PATIENT_HELD`. After release it is checked again and gets its own reason |
| EC-07 | A dependent row moves from a held patient to a valid one | Its newer version is checked against the new patient |
| EC-08 | A dependent row names no patient | `VALIDATION_FAILED`, because `patient_id` is required. No patient is held |
| EC-09 | An accepted severity of 5 is changed to 15 | Quarantine the new version. The output still shows 5 until it is corrected |
| EC-10 | A rejected row is later marked deleted | The record moves to the new version. If it is still rejected, commit a deletion record |
| EC-11 | A deletion record exists and a newer, active version is rejected | The output still shows the record as deleted until a version is accepted |
| EC-12 | A quarantined dependent row is physically deleted | Pass on the DELETE and close the record |
| EC-13 | A held patient is physically deleted | Pass on the DELETE. The hold stays for manual review |
| EC-14 | Crash after the commit, before quarantine is saved | Repeat the unit. The same rows are rejected again |
| EC-15 | Every row in a unit is rejected | Commit only deletion records, if any. Save quarantine, then progress |
| EC-16 | An approved YAML change relaxes a rule | Check the affected quarantined records again. Accepted records are not checked again |
| EC-17 | A row changes between the change pass and its retry | The retry uses the current values. The next pass returns the newer version |
| EC-18 | A bad `provider` row is corrected | The next run publishes it and closes its record. Rows that refer to it are then released |
| EC-19 | An EHR-ID registration succeeds but the commit fails | The repeated unit finds the same patient registered and continues |

## 8. Dependencies on other features
| Feature | Needed from it |
|---|---|
| F-01 Configuration | The settings and checks in section 3 |
| F-02 Connector | The current row by key, in a snapshot |
| F-03 Schema validation | Table structure is approved before rows are checked |
| F-04 Extraction | Units, change versions, dependency order and retry |
| F-06 Tokens | Tokens by `patient_id`, created only for accepted patient versions |
| F-07 Encryption | The HMAC key and its protection |
| F-08 Leak scan | The keys of the records it rejects |
| F-09 Output | Deletion records, and idempotent commits |
| F-11 State | Quarantine, history, accepted keys and the registry's storage |

### Effects on F-04
These changed behaviour described in the F-04 document, which has been updated with approval.

| F-04 before | With F-05 |
|---|---|
| FR-13: the quarantine record keeps the original change version and operation | It moves to the latest rejected version |
| FR-13: only `TOKEN_MISSING` causes quarantine, and the record has no reason code | Any reason in FR-04, stored in the record |
| FR-13: a `TOKEN_MISSING` row with `isDeleted = true` is only quarantined | A deletion record is also committed |
| FR-16: a full table is published whole | It is published without its rejected rows |
| `test_fr13_later_change_closes_or_keeps_the_record` expected an unchanged record | Expects the latest version |

## 9. Monitoring
Per table and run: rejected records by reason, released records, deletion records and token retries. Overall: open
records by reason and age, held patients, and records waiting for review. Counts only. Delivering them is
not assigned to a feature.

## 10. Acceptance criteria
"In contract" means F-05 proves its part with the in-memory version, and the feature that builds the
real one must prove the rest.

| ID | Criterion | Proved by |
|---|---|---|
| AC-01 | Every configured rule is applied, and an unusable rule stops the run | F-05 |
| AC-02 | Row values are checked against their YAML types, without conversion | F-05 |
| AC-03 | Required, nullable, format, range, uniqueness and reference rules are enforced where configured | F-05. No business rules are configured |
| AC-04 | A duplicate EHR-ID is found before the patient is committed | F-05; registry in contract |
| AC-05 | The registry stores no plaintext EHR-ID | F-07 and F-11 |
| AC-06 | A later duplicate does not affect the first patient or their output | F-05 |
| AC-07 | Dependent records of a held patient are held | F-05 |
| AC-08 | An invalid dependent record does not hold its patient or other records | F-05 |
| AC-09 | Every rejected record has exactly one primary reason code | F-05 |
| AC-10 | The same row and YAML always give the same reason, for the same saved state | F-05 |
| AC-11 | Quarantine records are encrypted and retained | F-11. Rejected values are not stored (section 14, item 1) |
| AC-12 | Every extracted record is accepted, quarantined or read again; none is lost | F-05 |
| AC-13 | A corrected record is released | F-05 |
| AC-14 | Releasing twice has no duplicate effect, and parents are released first | F-05; output in contract |
| AC-15 | An older version cannot replace a newer one | F-05; output in contract |
| AC-16 | `isDeleted = true` is preserved, and a rejected deletion does not leave the record active | F-05; output in contract |
| AC-17 | A record open for 90 days is flagged and never purged | F-05; storage in contract |
| AC-18 | A failure of validation, the registry or state cannot cause a row to be accepted | F-05 |
| AC-19 | Quarantine records and their history can be audited | F-05; storage in contract |
| AC-20 | No EHR-ID, HMAC, key or row value appears in a log, alert or exception | F-05 |

AC-12 needs a test that counts records: extracted equals accepted plus quarantined.

## 11. Decisions
| Topic | Decision |
|---|---|
| Rules | From the YAML only; unusable rules stop the run |
| Reason codes | One per record, in the order given by `reason_order` |
| Rejected values | Not stored. Reprocessing reads the source again |
| Later duplicate EHR-ID | Quarantine the later patient only |
| Changed EHR-ID | `IDENTITY_CONFLICT`; hold until approved |
| Approvals | No approval route yet. EHR-ID changes and 90-day reviews stay open |
| Business rules | None |
| Empty `patient_id` in the assignment tables | Rejected (`required: true`) |
| Reference checks | `provider_id`, `device_id` and `symptom_id` only |
| Patient failure | Hold the patient and all dependent records; keep earlier output |
| Dependent-row failure | Quarantine that row only |
| Bad row in a full table | Quarantine it and publish the rest |
| Rejected logical deletion | Quarantine it and commit a deletion record |
| Quarantined version | The latest rejected one |
| Corrections | In the source only |
| Retention | Review at 90 days; no automatic purge |
| Failure of a check | Stop the table; the rows are read again |

## 12. Open questions
| # | Question | Needed before |
|---|---|---|
| 1 | How is the HMAC key rotated, and how is the registry rebuilt or reconciled after a loss? Changing the key invalidates every stored HMAC | F-07, F-11 |
| 2 | What is the approved EHR-ID normalisation? Proposed: trim spaces and use upper case, after the format check. With today's pattern this changes nothing | F-07 |
| 3 | Should a high rejection rate stop a table? A source fault could quarantine most of it with exit code `0` | Production use |
| 4 | Who owns each rule and its limits? | Production use |
| 5 | How many quarantine records are expected? Holding one patient can hold many observations | F-11 |
| 6 | Who may approve an EHR-ID change or decide a 90-day review, and how does the decision reach the agent? Records stay open until this is specified | Closing those records by hand |

## 13. Where it is built
| File | Contents |
|---|---|
| `agent/core/validate.py` | Checks on row values and the choice of reason code |
| `agent/core/pipeline.py` | Holds, quarantine, deletion records, retry and release. Extends `_separate`, `_save_quarantine` and `_retry_quarantined` |
| `agent/core/interfaces.py` | The contracts in section 4 |
| `agent/core/schedule.py` | Alert text and exit codes |
| `agent/config/loader.py` | The settings and checks in section 3 |
| `config/classification.yaml`, `config/source.yaml` | The new settings, through a pull request |
| `tests/fakes.py` | In-memory registry, history and accepted keys |
| `tests/test_validate.py`, `tests/test_quarantine.py`, `tests/test_config_loader.py` | Tests, named after the requirement they prove |

The YAML and the loader must change together, because the loader refuses unknown settings.

Left for other features: the real registry, storage and tokens, writing deletion records, and
everything about `LEAK_SCAN_HIT` except the code itself. F-08 must define how it reports rejected keys.

## 14. Corrections to the supplied specification
1. **The original rejected payload is not stored.** F-04 FR-13 already decided this: the agent
   cannot decrypt its own output, so a copy could not be used for a retry. Confirmed for F-05.
2. The sample YAML was illustrative. The current structure stays: `rules` is a mapping, not a list
   of named rules, and `version` is an integer.
3. The sample's `timestamp` type is not used, because in SQL Server it means `rowversion` (F-03).
4. Dependent tables refer to `patient_id`, not `ehr_id`. They have no `ehr_id` column.
   `patient_token` is not a source column.
5. The approved limits stay: severity 1 to 10 instead of 0 to 10, and `^EHR\d{7}$` instead of
   `^[A-Z0-9-]+$`.
6. `PATIENT_HELD` comes before `TOKEN_MISSING`. A new patient in quarantine never gets a token, so
   the supplied order would hide the real reason.
7. `IDENTITY_CONFLICT` follows `EHR_DUPLICATE`, because both come from the same lookup.
8. `LEAK_SCAN_HIT` comes last, because F-08 scans after rows have been validated and split.
   `DUPLICATE_RECORD` is reserved.
9. The patient hold registry is the patient's open quarantine record, not a second store.
10. Billing records are not held, because no such table is configured. One would be held if it is
    added with a `patient_key` column.
11. The lifecycle uses the F-04 statuses (FR-11).
12. Records are released in event-time order within a unit only. Order across units has no effect.
13. History is kept for quarantined records only. Accepted records carry their execution ID, YAML
    version and change version in their metadata.
14. The agent cannot confirm that the source database has a unique constraint on EHR-ID. It is not
    relied on.
15. Added: deletion records (FR-10), full tables (FR-08), a changed EHR-ID (FR-05), and the hold that
    stays after a physical delete (FR-06). The supplied text did not cover them.
16. Added settings: `reason_order`, `reasons`, `references`, `event_time` and `review_after_days`.
17. Section 17 of the supplied text: items 1, 2 and 4 to 6 are open questions 1, 4, 5 and 6.
    Item 3 is settled: corrections are made only in the source. Items 7 and 8 are settled by FR-14, FR-06 and FR-11.
