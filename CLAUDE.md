# RPM extraction agent

Specification: docs/spec.md. Build one feature (F-01 to F-13) at a time, in the order in section 8.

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
    pip install -e ".[dev]"
    pytest
