# F-06: Tokenisation

**Status:** Token step, stand-in and configuration built, and tested with an in-memory registry. The production
client, Azure registry and EHR-ID correction wait for OD-06 (section 14), whose contract is provisional.
**Priority:** Critical

Source: F-06 Tokenisation requirements, as supplied, with the corrections listed in section 17.
Acceptance criteria have the same numbers as in the supplied text.

## 1. Problem statement
Patient records from several source systems must be linkable in Azure without exposing the EHR-ID.
Each patient needs a random, stable and globally unique token that links their records, symptoms,
notes and device data.

- The same patient in the same organisation always has the same token.
- The same EHR-ID in two organisations has two different tokens.
- Two patient identities never share a token.
- The EHR-ID never appears in clinical output or logs.

If a token cannot be obtained or verified, the clinical output that needs it is not published.

### Scope
| Part | Built by |
|---|---|
| The token step: registry lookup, request, response checks, retry, failure handling | F-06, now |
| Configuration, error codes, alerts, and refusal of the stand-in outside development | F-06, now |
| Development stand-in service | F-06, now |
| Contracts for the service, registry, protected keys and audit, with in-memory versions for tests | F-06, now |
| Client for the production tokenisation service | F-06, after OD-06 is settled |
| Azure Patient Token Registry | F-06, after its storage is chosen |
| EHR-ID correction (FR-09) | F-06, after OD-06 and an approval route are settled |
| HMAC key and its protection | F-07 |
| Replacing `patient_id` and EHR-ID with the token in clinical output | F-08 and F-09, using `tokens_for()` |
| Storage of audit records | F-11 |

### Terms
| Term | Meaning |
|---|---|
| Service | The external tokenisation service. The only authority that issues tokens |
| Registry | The Azure Patient Token Registry. It stores tokens that were issued, and never creates one |
| Identity | Organisation ID and normalised EHR-ID together |
| Assignment | The registry entry that gives one identity its token |
| Patient link | The registry entry that connects a source's `patient_id` to an assignment |
| Lookup key | The HMAC of an identity, used to find its assignment |
| Idempotency key | A different HMAC of the same identity, sent with every request for it |
| Patient table, dependent table, hold | As in the F-05 document |

## 2. Functional requirements

### FR-01: Patient identity
The identity is the organisation ID and the EHR-ID. The EHR-ID alone is never used as a global key.

| Organisation | EHR-ID | Token |
|---|---|---|
| ORG-01 | EHR0000100 | TKN-ABC |
| ORG-01 | EHR0000200 | TKN-XYZ |
| ORG-02 | EHR0000100 | TKN-PQR |

The tokens in this document are shortened examples. The organisation ID is `organisation_id` in
`config/source.yaml`.

The EHR-ID is normalised before it is sent or hashed: trim spaces and use upper case, after the
F-05 format check. With today's pattern this changes nothing (section 14, question 1).

### FR-02: Tokens
A production token is:

- issued by the service, at random, and globally unique;
- stable for the life of the patient;
- free of any EHR-ID or organisation information, and not a hash of the EHR-ID;
- treated as a sensitive pseudonymous identifier. It is not anonymous.

The agent never generates a production token, and never replaces one that exists.

### FR-03: The token step
Tokens are obtained inside each unit of the patient table, including units that release quarantined
patients (F-05, FR-11).

1. Read the rows in a snapshot, then close it.
2. Validate them and register their EHR-IDs (F-05). A rejected patient gets no token.
3. Look up the accepted patients in the registry, and reuse every `ACTIVE` token. The service is not called for them.
   A patient whose link points to another identity is a conflict, found before any request is sent.
4. For each identity without an assignment, save a `PENDING` assignment.
5. Send a request for every `PENDING` identity, including those left by an earlier run.
6. Check each response (FR-06), then make the assignment `ACTIVE` and save the patient link in one step.
7. Stage and commit the unit only if every accepted patient in it has an `ACTIVE` token.

- A row with `isDeleted = true` needs a token like any other accepted row.
- A physical delete has no row and needs no token. The patient's assignment is kept.
- If the same identity is already `ACTIVE` through another source, only the patient link is added.
- Steps 3 to 6 never run inside a snapshot, so a slow service does not hold a source transaction open.

### FR-04: The gate before clinical output
No dependent table starts until every accepted patient has a verified token.

| Situation | Result |
|---|---|
| Every patient unit committed, nothing under investigation | Dependent tables start |
| A token could not be obtained | The patient table fails. Dependent tables are blocked with `DEPENDENCY_FAILED` |
| Any assignment of this organisation is `UNDER_INVESTIGATION` | `ready()` is false. Dependent tables do not start, with `TOKEN_PUBLICATION_BLOCKED` |
| A `PENDING` assignment is left over, but the patient table completed | Dependent tables start. Its patient was deleted or is held, so no accepted patient waits for it |

Example: a unit has 1,000 accepted patients, and 50 requests time out on every attempt.

- The 950 tokens that were issued stay in the registry.
- The unit is not committed, and the checkpoint does not move.
- The patient table fails, and no dependent table publishes anything in this run.
- The next run reads the unit again. It reuses the 950 tokens and requests only the other 50.

The gate covers tokens only. F-04 still commits each unit separately, so a later failure that has
nothing to do with tokens can leave some tables newer than others. Patient units committed before the failure
also stay: each of their patients has a verified token.

Two cases do not close the gate:

- A **held** patient (F-05, FR-06) gets no token, and only that patient's records are held.
- A dependent row whose patient was inserted after the patient table was read has no token yet. The row
  alone is quarantined with `TOKEN_MISSING` and tried again later (F-04, FR-13).

### FR-05: Idempotency and concurrent requests
Every request for an identity carries the same idempotency key, in every attempt and every run. If a response is
lost, the repeated request must return the token that was already issued.

- The key is a keyed HMAC of the identity (FR-08). It does not reveal the EHR-ID and is not the token.
- It differs from the registry's lookup key, so the lookup key never leaves Azure and the agent.
- If two workers request the same identity at once, the service must give both the same token.
- Activation is atomic. The worker that comes second finds an `ACTIVE` assignment: the same token is
  a success, and a different one is `TOKEN_MISMATCH`.

### FR-06: Checking a response
A token is accepted only if all of these hold:

| Check | Code if it fails |
|---|---|
| The response is complete and follows the agreed contract and version | `TOKEN_INVALID_RESPONSE` |
| The correlation ID is the one that was sent | `TOKEN_INVALID_RESPONSE` |
| The token is present and the whole value matches `token_pattern` | `TOKEN_INVALID_RESPONSE` |
| No field of the response contains the EHR-ID | `TOKEN_INVALID_RESPONSE` |
| The identity has no other token | `TOKEN_MISMATCH` |
| The token belongs to no other identity | `TOKEN_COLLISION` |
| The patient link does not already point to another identity | `TOKEN_REGISTRY_CONFLICT` |

The service guarantees global uniqueness. The registry's own constraints are a further safeguard.

A mismatch can be seen only when the service is called. Because `ACTIVE` tokens are reused, it
appears when two workers compete, or during reconciliation (FR-10), and not in an ordinary run.

### FR-07: Retry and failure
| Failure | Handling |
|---|---|
| Timeout, or the service is temporarily unavailable | Repeat with exponential backoff and jitter, using the same idempotency key |
| Every attempt used | `TOKEN_RETRY_EXHAUSTED`. The assignment stays `PENDING` and the patient table fails |
| Authentication or authorisation refused | Never retried. The patient table fails |
| The registry cannot be written | Repeat the write with the same backoff, then `TOKEN_REGISTRY_WRITE_FAILED` |
| Invalid response, mismatch, collision or registry conflict | **Stop the run** |

When one request has used every attempt, no new request starts and the active ones finish. Otherwise a
service that is down would be tried again for every patient in the unit. Tokens received are still saved.

The token step makes its own attempts. F-04 does not repeat the unit because of a token failure.

**Stop the run** means:

1. No new unit starts, in any table, including tables that do not depend on patients.
2. Units that are already running in other tables finish and commit, because they need no new token.
3. The patient unit is discarded. Its checkpoint does not move.
4. Independent tables that did not finish report `TOKEN_PUBLICATION_BLOCKED`. Tables that depend on the
   patient table report `DEPENDENCY_FAILED`, as after any other failure.
5. One `CRITICAL` alert is raised.

For a mismatch, collision or registry conflict, the affected assignment also becomes `UNDER_INVESTIGATION`. For a
collision it is the newer identity. The registry marks it in the same step that finds the conflict, so a
conflict is never found and left `ACTIVE`. The one exception is a conflicting patient link, which is found by a
read. If marking it then fails, the run still stops, and the next use of that patient finds it again. Existing tokens are never changed, and no replacement is requested.
An invalid response leaves the assignment `PENDING`, because nothing was accepted.

In later runs an assignment that is `UNDER_INVESTIGATION` is never requested again. A patient unit that
contains it fails with `TOKEN_PUBLICATION_BLOCKED`, and the gate stays closed (FR-04). Only an
authorised decision can clear it, and none is defined yet (section 14, question 8).

### FR-08: Protected keys
Both keys are HMAC-SHA256 with a secret key that `agent/core` never sees.

```text
lookup key      = HMAC(secret, field("token-lookup") + field(organisation ID) + field(EHR-ID))
idempotency key = HMAC(secret, field("token-request") + field(organisation ID) + field(EHR-ID))
field(x)        = length of x in bytes, then x in UTF-8
```

- The length prefix is needed. Joining the plain values would give `ORG-1` + `1E` and `ORG-11` + `E` the same input.
- F-05's identity registry uses the same lookup key. Its input therefore gains the organisation (section 16).
- The HMAC key version is saved with each assignment. A `PENDING` request keeps the version it started
  with, so its idempotency key does not change if the secret is rotated.
- The secret is kept in Azure Key Vault or the approved equivalent. F-07 provides it.

### FR-09: EHR-ID correction (contract only)
The source workflow does not allow an EHR-ID to change. If one does, F-05 rejects the row with
`IDENTITY_CONFLICT` and holds the patient. **It never causes a token request**, because the new
EHR-ID would look like a new identity and get a new token.

When corrections are built, an authorised one must:

1. Verify the patient's existing link and assignment.
2. Validate the new EHR-ID, and confirm that no other patient of the organisation has it. Otherwise
   stop with `TOKEN_IDENTITY_CONFLICT`.
3. Send the correction to the service, and add the new identity to the **same** token in the registry.
4. Record the correction in the audit history.

| Before | After |
|---|---|
| ORG-01, EHR0000100: TKN-ABC | ORG-01, EHR0000200: TKN-ABC |

- The token never changes, so historical records need no change.
- The old EHR-ID stays reserved for that patient, as F-05 requires. It is never given to another.
- If the service and registry cannot be updated together, the correction stays pending and the patient
  stays held until they agree (`TOKEN_CORRECTION_FAILED`).
- Giving a patient a different token is not a correction. It needs identity-management approval, a
  documented reason, an audit entry, and a check of historical links.

### FR-10: Recovery
No staged rows are kept for recovery. Uncommitted rows are read from the source again, as in F-04.

| What survives a failure | Where |
|---|---|
| Issued tokens, and requests that are still pending | Registry |
| Checkpoints and pass progress | State store (F-11) |
| Output committed earlier | Output (F-09) |

| Crash | The next run |
|---|---|
| Before the request is sent | Finds `PENDING` and sends it |
| After the service issued the token, before the registry saved it | Finds `PENDING`, sends the same idempotency key and receives the same token |
| After activation, before the unit is committed | Finds `ACTIVE` and reuses it |

The second case relies on the service's idempotency guarantee. Without it, recovery is not safe
(section 14, question 4).

Reconciliation compares the registry with the service, for example after the registry is restored. It
never overwrites a token. If the two disagree, it stops with `TOKEN_RECONCILIATION_FAILED`. It is built
with the production client, because it depends on what the service offers.

### FR-11: Development stand-in
A local stand-in issues random tokens when the real service is not available. It keeps its mapping
in a file, so that tokens stay the same between development runs.

- Tokens come from a cryptographic random source: `TKN-` and 32 hexadecimal characters.
- The mapping is by organisation and EHR-ID. Different organisations get different tokens.
- A new mapping is on disk before its token is returned. The file is replaced in one step, and
  concurrent requests are handled one at a time.
- An unreadable or damaged file is an error. The stand-in never starts again with an empty one,
  because every patient would get a new token.

The mapping file holds synthetic EHR-IDs in plaintext. This is the project's only exception to the
rule against plaintext on disk. The file must:

- be in a folder of its own under `state/`, which git ignores. The stand-in creates the folder with access
  for its account only, and does not change the access of a folder that already exists;
- be readable only by the account that runs the agent;
- never be copied to another environment or used with real EHR-IDs.

### FR-12: Refusing the stand-in outside development
Before any data is read, the agent checks the configuration. The stand-in is allowed only if **both** hold:

1. `environment` is exactly `development`.
2. The source server is `localhost`, by the same test that F-02 uses for certificates.

Otherwise the agent stops with `TOKEN_STANDIN_PRODUCTION_BLOCKED` and exit code `3`. `environment` has no
default, so a missing value also stops the agent. `validate-config` makes the same check.

Production deployment must also prevent it, for example by leaving the stand-in out of the package. The
agent cannot check that itself.

### FR-13: Audit
An audit entry is added for each of these, and is never changed or removed:

- a token issued, a repeated request, and a registry write or its failure;
- a mismatch, collision or conflict;
- a correction, an investigation and its decision;
- recovery and reconciliation.

An entry holds the event, time, execution ID, correlation ID, an assignment reference, key version,
service version and result code. The assignment reference is a random ID. An entry never holds an EHR-ID, token,
HMAC or `patient_id`.

An entry for a new or changed assignment is saved in the same step as the change.

## 3. Token registry
The registry has two kinds of entry.

**Assignment**, one for each identity:

| Field | Description |
|---|---|
| Assignment reference | Random ID, used in audit entries |
| Organisation ID | |
| Lookup key | HMAC of the identity (FR-08) |
| Key version | The HMAC key version used |
| Token | Empty while `PENDING` |
| Status | See below |
| Service version | The contract or service version that issued the token |
| Created, last verified | Times in UTC |

**Patient link**, one for each patient in a source:

| Field | Description |
|---|---|
| Source ID and `patient_id` | Together they identify the patient row |
| Assignment reference | The patient's assignment |

Dependent rows hold `patient_id` and not the EHR-ID, so the link is how they find a token. Two sources of one
organisation can link to the same assignment. That is what makes their records linkable.

| Status | Meaning |
|---|---|
| `PENDING` | A request was prepared, and no valid token has been saved |
| `ACTIVE` | The token was issued, checked and saved. Only these may be used |
| `UNDER_INVESTIGATION` | A mismatch, collision or conflict was found |

The registry must enforce:

- one assignment for each organisation, lookup key and key version;
- one link for each source ID and `patient_id`;
- no token in two assignments, in any organisation. A correction adds an identity to an existing assignment;
- no change to a saved token;
- atomic and repeatable writes;
- least-privilege access and an audit entry for every change.

It never stores an EHR-ID. Key rotation must keep every existing assignment findable (section 14, question 6).

## 4. Tokenisation service contract (OD-06)
Provisional. It must be settled and tested before production use.

| The request carries | The response carries |
|---|---|
| Organisation ID | Token |
| EHR-ID | The same correlation ID |
| Idempotency key | Status |
| Correlation ID, new for each attempt | Contract or service version |

The response must never contain the EHR-ID.

The service must guarantee:

1. The same token for the same identity.
2. Separate identities for separate organisations.
3. Globally unique tokens.
4. Idempotent requests, including after a lost response.
5. Safe handling of concurrent requests.
6. Authorised EHR-ID correction that keeps the token.
7. Authenticated, encrypted communication.
8. Defined timeouts and error responses.
9. An audit trail of tokens issued and corrected.

If a guarantee is broken, the agent stops (FR-07). It never makes up for it by creating a token.

## 5. Configuration
`config/source.yaml`. The values are proposals (section 14, question 3).

```yaml
environment: development             # new, required; development or production
tokenisation:                        # new, required
  implementation: stand_in           # stand_in or service
  mapping_file: state/stand_in/token_mapping.json     # stand_in only
  token_pattern: '^TKN-[0-9a-f]{32}$'
  request_timeout_seconds: 10
  max_parallel_requests: 4
  retry:
    max_attempts: 5
    initial_delay_seconds: 1
    max_delay_seconds: 30
    backoff_multiplier: 2
    jitter: 0.2                      # each delay varies by up to 20%
```

This `retry` is for one request to the service. `extraction.token_retry` is different: it decides when a
dependent row quarantined with `TOKEN_MISSING` is tried again.

The loader must reject:

| Problem | Code |
|---|---|
| A missing, unknown or wrongly typed setting | `CONFIG_INVALID` |
| `stand_in` without a `mapping_file`, or with one that is not in a folder of its own under `state/` | `TOKEN_CONFIG_INVALID` |
| `service` with a `mapping_file` | `TOKEN_CONFIG_INVALID` |
| `service`, until the production client is built | `TOKEN_CONFIG_INVALID` |
| A `token_pattern` that is not a valid pattern | `TOKEN_CONFIG_INVALID` |
| `initial_delay_seconds` above `max_delay_seconds` | `TOKEN_CONFIG_INVALID` |
| `stand_in` where FR-12 does not allow it | `TOKEN_STANDIN_PRODUCTION_BLOCKED` |

The service address and credentials are added with the production client. Credentials never go in the YAML.

## 6. Contracts
Defined in `agent/core/interfaces.py`.

| Contract | Change |
|---|---|
| `PatientTokens` | Keep `ready()` and `existing()`, which return only `ACTIVE` tokens as present. Add `issue()`: takes a unit's accepted EHR-IDs by patient, and returns only when every one has an `ACTIVE` token. Add `tokens_for()`: the tokens for a set of patients, for F-08. Add `counts()`, for monitoring |
| `Tokeniser` | `token_for()` takes a request and returns a response, with the fields in section 4, instead of a bare string |
| `TokenRegistry` (new) | Find assignments and links; prepare a `PENDING` assignment; activate it with its link; mark it `UNDER_INVESTIGATION`. Writes include their audit entry |
| `IdentityKeys` (new) | The lookup key and the idempotency key of an identity, with the key version. It does not give out the secret |

- EHR-IDs, tokens, HMACs and `patient_id` are left out of every `repr`.
- The agent still has no way to decrypt anything.
- A failed service call raises a coded error. It never carries the service's text or the request.

## 7. Security and privacy
- The EHR-ID is sent only to the service, over an authenticated TLS connection with certificate validation.
- No EHR-ID, token, HMAC, `patient_id`, key, request or response appears in a log, alert, metric or exception.
- The registry is encrypted at rest and in transit. It links `patient_id` to tokens, so it is as sensitive as the source data.
- The production agent signs in with Managed Identity or the approved equivalent. Secrets stay in the approved store.
- Only the agent may write assignments. Only the identity-management workflow may make corrections.
- Tokens must not be used to match patients across organisations.

## 8. Error handling
| Code | Meaning | Severity | Effect |
|---|---|---|---|
| `TOKEN_SERVICE_UNAVAILABLE` | The service could not be reached | High | Retry. Reported as the cause of `TOKEN_RETRY_EXHAUSTED` |
| `TOKEN_REQUEST_TIMEOUT` | A request timed out | High | The same |
| `TOKEN_RETRY_EXHAUSTED` | Every attempt failed | High | Fail the patient table |
| `TOKEN_AUTHENTICATION_FAILED` | The service refused the agent's identity | High | Fail the patient table |
| `TOKEN_AUTHORIZATION_FAILED` | The agent may not make the request | High | Fail the patient table |
| `TOKEN_REGISTRY_WRITE_FAILED` | A token could not be saved | High | Fail the patient table |
| `TOKEN_INVALID_RESPONSE` | The response failed a check | Critical | Stop the run |
| `TOKEN_COLLISION` | Two identities received one token | Critical | Stop the run |
| `TOKEN_MISMATCH` | One identity received a second token | Critical | Stop the run |
| `TOKEN_REGISTRY_CONFLICT` | A registry constraint or patient link disagrees | Critical | Stop the run |
| `TOKEN_PUBLICATION_BLOCKED` | Work did not start or finish because tokens are not settled | High | The table publishes nothing more |
| `TOKEN_CONFIG_INVALID` | The tokenisation settings cannot be used | Critical | Do not start |
| `TOKEN_STANDIN_PRODUCTION_BLOCKED` | The stand-in was selected where it is not allowed | Critical | Do not start |
| `TOKEN_IDENTITY_CONFLICT` | A correction conflicts with another patient | Critical | Reserved for FR-09 |
| `TOKEN_CORRECTION_FAILED` | A correction could not be completed | High | Reserved for FR-09 |
| `TOKEN_RECONCILIATION_FAILED` | The registry and service disagree | Critical | Reserved for FR-10 |

`TOKEN_LOOKUP_FAILED` (F-04) still means that the registry could not be read. `TOKEN_MISSING` (F-04,
F-05) is a reason for one row, not an error.

Exit codes are those of F-04. The two configuration codes give `3`. `TOKEN_REGISTRY_WRITE_FAILED` gives
`5`, like `STATE_FAILED`. The other codes raised during a run give `1`.

`CRITICAL` is a new alert severity. Until now alerts have used `HIGH` and `MEDIUM`.

## 9. Edge cases
| ID | Scenario | Expected behaviour |
|---|---|---|
| EC-01 | The response is lost after the token was issued | The repeated request returns the same token |
| EC-02 | The agent stops before the token is saved | The next run finds `PENDING` and repeats the request |
| EC-03 | Two workers request one identity | One assignment. Both get the same token |
| EC-04 | One EHR-ID in two organisations | Two identities and two tokens |
| EC-05 | Two sources of one organisation have the same patient | One token with two patient links |
| EC-06 | The patient is rejected by F-05 | No request and no assignment |
| EC-07 | An accepted patient's EHR-ID changes | `IDENTITY_CONFLICT` from F-05. No request |
| EC-08 | A patient with a token is rejected in a later version | The token stays. New dependent records are held |
| EC-09 | A patient is physically deleted | The assignment stays and the token is never given to anyone else |
| EC-10 | A patient is deleted while its request is pending | The `PENDING` entry stays and blocks nothing |
| EC-11 | An accepted patient row changes, but its EHR-ID does not | The token is reused without a request |
| EC-12 | The window closes during the token step | The active unit finishes, as in F-04. No new unit starts |
| EC-13 | The service is down for the whole window | The patient table fails. Independent tables continue. The next run continues from the checkpoint |
| EC-14 | The service returns an error text that quotes the EHR-ID | The text is dropped. Only a code is kept |
| EC-15 | A later run starts while an assignment is under investigation | Independent tables run. Dependent tables do not |
| EC-16 | The development mapping file is deleted | The stand-in issues a new token for a known patient. The registry keeps the first one. If the service is called for that identity, the result is `TOKEN_MISMATCH` |

## 10. Monitoring
Counts for each run: tokens reused, requested and issued; retries; failures by code; and assignments by status.
Also request latency. An event may carry the correlation ID, execution ID, organisation ID where
approved, retry count and error code. Delivering them is not assigned to a feature.

## 11. Dependencies
| Feature | Needed from it |
|---|---|
| F-01 Configuration | The settings and checks in section 5 |
| F-02 Connector | Patient rows, and the localhost test |
| F-03 Schema validation | The approved structure of the patient table |
| F-04 Extraction | Units, dependency order, checkpoints and the gate |
| F-05 Validation | Accepted patients only, and registered EHR-IDs |
| F-07 Encryption | The HMAC key, its versions and its protection |
| F-08, F-09 | Put the token, never the EHR-ID, in clinical output |
| F-11 State | Checkpoints, and storage of audit entries |
| OD-06 | The service contract |
| Azure | Registry storage, Key Vault, and access control |

## 12. Acceptance criteria
"In contract" means F-06 proves its part with the stand-in or an in-memory version. The production
client and registry must prove the rest.

| ID | Criterion | Proved by |
|---|---|---|
| AC-01 | The organisation ID and EHR-ID are sent to the service securely | Request content: F-06. TLS and sign-in: production client |
| AC-02 | A random token is returned for a valid identity | F-06, with the stand-in |
| AC-03 | Repeated requests for one identity return the same token | F-06, with the stand-in; in contract |
| AC-04 | The same EHR-ID in two organisations gets two tokens | F-06, with the stand-in; in contract |
| AC-05 | Tokens are globally unique | Detection: F-06. Guarantee: in contract |
| AC-06 | Assignments are saved in the Azure registry | In contract |
| AC-07 | The registry stores no EHR-ID | In contract |
| AC-08 | Existing tokens are reused, without a request | F-06 |
| AC-09 | An authorised correction keeps the token | Later (FR-09) |
| AC-10 | A correction cannot move one patient's identity to another | Later (FR-09). F-05 already rejects such a source change |
| AC-11 | Timeouts cause a limited number of retries, with backoff and jitter | F-06 |
| AC-12 | Every retry uses the same idempotency key, also in a later run | F-06 |
| AC-13 | An invalid response stops the run and raises an alert | F-06 |
| AC-14 | A collision stops the run and raises a critical alert | F-06 |
| AC-15 | A mismatch stops the run and keeps the original token | F-06 |
| AC-16 | A failed registry write is recovered without a different token | F-06; in contract |
| AC-17 | After a token failure, issued tokens and checkpoints are kept, and uncommitted rows are read again | F-06 |
| AC-18 | Work continues after the service recovers | F-06 |
| AC-19 | No dependent table publishes anything while an accepted patient has no verified token | F-06 |
| AC-20 | The stand-in refuses to start outside development | F-06 |
| AC-21 | The stand-in accepts only a localhost development source | F-06. It cannot prove that data is synthetic (section 14, question 5) |
| AC-22 | The EHR-ID never appears in clinical output or logs | Logs, alerts and errors: F-06. Output: F-08 and F-09 |
| AC-23 | Registry changes and corrections can be audited | F-06; storage in contract. Corrections: later |
| AC-24 | Output committed earlier stays available if a run fails | F-04; in contract |

## 13. Decisions
| Topic | Decision |
|---|---|
| Who issues tokens | The external service only. The agent never creates a production token |
| Identity | Organisation ID and EHR-ID |
| Publication | A token gate before dependent tables. F-04 unit commits stay |
| Recovery | Read the source again. No staged rows are kept |
| Registries | F-05's identity registry and the token registry stay separate and share the lookup key. They may share storage |
| Link to dependent rows | Source ID and `patient_id` in the token registry |
| Idempotency | A deterministic HMAC, separate from the lookup key |
| Temporary failure | Limited backoff with jitter, then fail the patient table |
| Invalid response, mismatch, collision, conflict | Stop the run, keep existing tokens, investigate |
| EHR-ID correction | Keeps the token. Specified as a contract, not built |
| Stand-in | Development and localhost only. Otherwise refuse to start |
| Scope | Core logic and stand-in now. Production client, registry and correction after OD-06 |

## 14. Open questions
F-06 is built with the default shown until a question is answered.

| # | Question | Default | Needed before |
|---|---|---|---|
| 1 | What is the approved EHR-ID normalisation? The same as F-05 question 2 | Trim spaces and use upper case | F-07 |
| 2 | What are the token's format, length and characters? | `token_pattern`, as in section 5 | Production client |
| 3 | Which timeout, retry and concurrency values suit the service? | Section 5 | Production client |
| 4 | If the registry cannot be written, must the token also be saved elsewhere, as the supplied text says? | No second store. The repeated request returns the same token | Production client |
| 5 | How is it proved that the stand-in sees only synthetic data? | It cannot be proved from the data. Require development and localhost | First use of the stand-in |
| 6 | How is the HMAC key rotated, and how are old lookup keys migrated? Also F-05 question 1 | Save the key version. No rotation yet | F-07 |
| 7 | Does the service accept batches, and at what rate? A first load can need `batch_rows` (100,000) requests in one unit | One request for each patient, `max_parallel_requests` at a time | Production client |
| 8 | Who approves corrections and decides investigations, and how does the decision reach the agent? Also F-05 question 6 | No route. The gate stays closed until one exists | Production use |
| 9 | Should one assignment under investigation block every dependent table, or only that patient? | Every dependent table | Production use |
| 10 | Which storage holds the registry, and what transactions does it guarantee? | In-memory for tests | Azure registry |

**OD-06** also has to settle the service's endpoints and schemas, the idempotency key's format and how long
it is remembered, collision handling, the correction operation and its authorisation, sign-in and credential
rotation, availability, and audit and reconciliation functions.

If the service forgets an idempotency key, a `PENDING` request repeated later could get a second token. Its
guarantee 1 must therefore not depend on how long the key is remembered.

Production use must not be approved until the guarantees in section 4 are defined and tested. The
stand-in is not evidence for any of them.

## 15. Where it is built
| File | Contents |
|---|---|
| `agent/core/interfaces.py` | The contracts in section 6 |
| `agent/core/tokens.py` | The token step: reuse, request, checks and retry, behind `PatientTokens` |
| `agent/core/pipeline.py` | Calls `issue()` for the patient table, after validation and before staging |
| `agent/core/schedule.py` | The closed gate, stopping the run, alert text and exit codes |
| `agent/protect/identity_keys.py` | The two HMACs (FR-08). F-07 will load the secret |
| `agent/config/hosts.py` | The localhost test, shared with F-02 |
| `agent/protect/tokenise.py` | The stand-in, and later the production client |
| `agent/config/loader.py`, `config/source.yaml` | The settings and checks in section 5 |
| `tests/fakes.py` | In-memory service, registry and keys |
| `tests/test_tokens.py`, `tests/test_standin.py` | Tests, named after the requirement they prove |

The YAML and the loader must change together, because the loader refuses unknown settings.

Until the production client is built, the loader refuses every source except localhost.

The stand-in rewrites its whole file for each new token. That suits small synthetic data, and is slow for
very large sets.

## 16. Effects on other documents
These changed behaviour described in other documents, which have been updated with approval.

| Document | Before | With F-06 |
|---|---|---|
| F-03 C-04, F-04 NFR-02 | Independent tables continue after a failure | A critical token failure stops them too |
| F-04 section 7 | `PatientTokens` has two operations | It has the operations in section 6 |
| F-04 FR-10 | Read, stage, validate, commit | For the patient table, tokens are issued before staging |
| F-04 section 12 | Plaintext `patient_id` is in the state store only | Also in the token registry |
| F-05 FR-05 | The HMAC input is the EHR-ID | The input in FR-08, which includes the organisation |
| F-05 FR-05 | One EHR-ID belongs to one patient | One patient **in each source**. Otherwise the second source of an organisation gets `EHR_DUPLICATE` and its records cannot be linked |

## 17. Corrections to the supplied specification
1. **Publication is not one atomic step for the whole run.** F-04 commits each unit. The token gate
   keeps clinical rows back until patients have tokens (FR-04). AC-19 is reworded.
2. **Staged data is not kept and resumed.** The project allows no plaintext on disk, and the agent cannot
   decrypt its own output. Uncommitted rows are read again (FR-10). AC-17 is reworded.
3. A token response is not saved in separate durable staging before the registry (section 14, question 4).
4. The supplied text calls data protection F-09. Here encryption is F-07, and F-09 is the output. The rule
   against plaintext on disk is a project rule.
5. The registry gains a patient link with source ID and `patient_id`. Without it, dependent rows could
   not find a token.
6. The HMAC input has length prefixes. `organisation_id + EHR-ID` was ambiguous.
7. The idempotency key is not the lookup key, so the lookup key is not sent outside.
8. Example EHR-IDs follow the approved pattern `^EHR\d{7}$`.
9. A missing token for a single late row still quarantines that row (F-04, FR-13) and does not stop the run.
10. Billing records are not covered, because no such table is configured.
11. `TOKEN_SERVICE_UNAVAILABLE` and `TOKEN_REQUEST_TIMEOUT` are reported as the cause of
    `TOKEN_RETRY_EXHAUSTED`, so that one failure raises one alert.
12. Added: the `environment` setting, the localhost condition, and `max_parallel_requests`.
13. Cleanup of abandoned staging data is left to F-09, because F-06 stages nothing.
