# F-02: Source connector

Source: SQL Server Extraction Agent specification, Draft 0.2, with the corrections
listed at the end.

## Problem statement
Database engines expose schema and changes differently. The rest of the agent must not
depend on which engine is used.

## Functional requirements
- Every connector implements the same interface.
- Build SQL Server now; PostgreSQL and MySQL later.

## Constraints
- Read-only source account.
- Connection is encrypted and the certificate is validated. The only exception is
  `localhost` in development; for any other server, turning validation off is refused.
- Only the connector knows the database engine.

## Interface
`Connector` in `agent/core/interfaces.py`.

| Operation | Returns |
|---|---|
| `describe_schema()` | Tables, columns, types, nullability, and key columns in key order |
| `current_position()` | An opaque change position |
| `full_read(table, after_key, limit)` | Rows ordered by key |
| `changes_since(table, position)` | Inserted, updated and deleted rows |
| `position_is_valid(table, position)` | False if change history has expired |

`describe_schema()` returns every table in the configured schema except system tables, with
all their columns, so F-03 can find tables and columns that are not in the YAML. A table that
does not exist, or that the account cannot see, is left out. F-03 then fails a configured
table alone, but it cannot report an unlisted table that the account cannot see.

Each column has a general type for comparison (listed in the F-03 document) and the engine's
own type, which the connector uses when paging.

`changes_since()` checks the position before and after reading. If it raises, discard the
rows already received and restart from the saved position.

A connector is not thread-safe. Use one per worker.

Capture `current_position()` before starting a full read or `changes_since()`, and save
it only after the work succeeds. Changes made during the read are then picked up next
time. Some rows may be read twice, so loading must be by key.

## Engines
| Engine | Change detection | Status |
|---|---|---|
| SQL Server | Change Tracking, full reload | Build now |
| SQL Server | rowversion, CDC | Later, if needed |
| PostgreSQL | Logical replication, or a timestamp watermark | Later |
| MySQL | Binary log, or a timestamp watermark | Later |

## Edge cases
- Timestamp and rowversion watermarks miss deletes, so they need a periodic key comparison.
- [New] Composite keys must page and sort correctly.

## Error handling
| Condition | Handling |
|---|---|
| [New] Connection drops or query times out | 3 attempts in total, waiting 2 s then 4 s, then fail the unit. `changes_since()` does not retry once it has returned a row |
| [New] Authentication or certificate failure | Do not retry; stop and alert |
| [New] Change Tracking not enabled on a table set to use it | Fail that table with `CT_NOT_ENABLED`. A missing VIEW CHANGE TRACKING permission gives the same code |
| [New] Source account has write permission | Refuse to run. Any permission outside a read-only allowlist counts, including EXECUTE |

## Acceptance criteria
- Adding an engine means adding one connector class, with no change to classification,
  encryption or output.

## Decisions
- Retry: 3 attempts, 2 s then 4 s. Connect timeout 15 s, query timeout 300 s. All are settings.
- Error codes: `CONNECTION_FAILED`, `QUERY_TIMEOUT`, `QUERY_FAILED`, `AUTH_FAILED`,
  `CERTIFICATE_FAILED`, `INSECURE_CONNECTION`, `CT_NOT_ENABLED`, `POSITION_EXPIRED`,
  `WRITE_PERMISSION`, `TABLE_NOT_FOUND`, `NO_KEY`.
- Errors carry the code, table and SQLSTATE only. Driver text can contain row values.
- Boundary with F-04: the connector provides all five operations. Choosing full or
  incremental and saving positions happen outside it.

## Open questions
- Where do alerts go? The connector only raises coded errors.

## Corrections to Draft 0.2
1. `describe_schema()`: keys were missing from the code interface; added with F-02.
2. rowversion added to the edge case about missed deletes.
3. rowversion moved from "Build now" to "Later"; no configured table uses it.
4. Rule added for when to capture and save the change position.
5. Localhost exception to certificate validation stated.
6. Write permission decided: refuse to run.
