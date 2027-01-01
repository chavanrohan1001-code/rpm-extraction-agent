"""F-04 to F-06: runs every table in the window, in dependency order, max_parallel at once."""
import time as clock
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo

from agent.config.loader import Config, WindowConfig
from agent.core.errors import ConnectorError
from agent.core.interfaces import (Connector, IdentityRegistry, Output, PatientTokens,
                                   StateStore)
from agent.core.pipeline import Services, TableResult, TableStatus, extract_table
from agent.core.schema import Alert, RunContext, SchemaReadError, Status, check_schema
from agent.core.tokens import STOP_RUN_CODES

COMPLETED, INCOMPLETE = TableStatus.COMPLETED, TableStatus.INCOMPLETE
NOT_READY, FAILED, BLOCKED = TableStatus.NOT_READY, TableStatus.FAILED, TableStatus.BLOCKED

_COMMIT_CODES = {"OUTPUT_COMMIT_FAILED", "CHECKPOINT_CONFLICT", "STATE_FAILED",
                 "TOKEN_REGISTRY_WRITE_FAILED"}
_SOURCE_CODES = {
    "SOURCE_SCHEMA_READ_FAILED", "CONNECTION_FAILED", "QUERY_TIMEOUT", "QUERY_FAILED",
    "AUTH_FAILED", "CERTIFICATE_FAILED", "INSECURE_CONNECTION", "WRITE_PERMISSION",
    "CT_NOT_ENABLED", "SNAPSHOT_TRANSACTION_FAILED", "SNAPSHOT_CONFLICT", "DEADLOCK_DETECTED",
    "PAGINATION_FAILED"}
# code: (message, action required)
_TEXT = {
    "POSITION_EXPIRED": (
        "The saved change position is no longer valid. The checkpoint was kept.",
        "Approve a full resynchronisation of the table."),
    "CT_NOT_ENABLED": (
        "Change Tracking is off, or the account cannot read it.",
        "Ask the source owner to turn it on or grant VIEW CHANGE TRACKING."),
    "SNAPSHOT_TRANSACTION_FAILED": (
        "A snapshot of the source could not be opened or was lost.",
        "Check that snapshot isolation is on, and that tempdb has enough space."),
    "BATCH_TIMEOUT": (
        "A unit reached its time limit. Its uncommitted work was discarded.",
        "Run again. If it repeats, lower batch_rows."),
    "SCHEMA_CHANGED_DURING_RUN": (
        "The source schema changed after it was checked.",
        "Review the source schema and run again."),
    "OUTPUT_COMMIT_FAILED": (
        "The output could not be committed. The checkpoint was not moved.",
        "Check the output location and run again."),
    "FULL_EXTRACTION_FAILED": (
        "The full extraction did not finish. The previous output was kept.",
        "Correct the cause and run again."),
    "CHECKPOINT_CONFLICT": (
        "Another worker holds the table or has moved its checkpoint.",
        "Make sure that only one run is active, then run again."),
    "STATE_FAILED": (
        "The saved extraction state could not be read or written.",
        "Check the state store. Do not delete it."),
    "TOKEN_LOOKUP_FAILED": (
        "Patient tokens could not be looked up.", "Check the token service and run again."),
    "TOKEN_RETRY_EXHAUSTED": (
        "The tokenisation service did not answer. Issued tokens were kept.",
        "Check the service and run again."),
    "TOKEN_SERVICE_UNAVAILABLE": (
        "The tokenisation service could not be used.", "Check the service and run again."),
    "TOKEN_AUTHENTICATION_FAILED": (
        "The tokenisation service refused the agent's identity.",
        "Check how the agent signs in to the service."),
    "TOKEN_AUTHORIZATION_FAILED": (
        "The agent may not request tokens.", "Check the agent's permissions in the service."),
    "TOKEN_REGISTRY_WRITE_FAILED": (
        "A token could not be saved. The request is repeated in the next run.",
        "Check the token registry and run again."),
    "TOKEN_INVALID_RESPONSE": (
        "The tokenisation service gave an invalid response. The run was stopped.",
        "Contact the service owner before running again."),
    "TOKEN_COLLISION": (
        "Two patients were given the same token. The run was stopped.",
        "Ask the service owner to investigate. Do not change the registry."),
    "TOKEN_MISMATCH": (
        "A patient was given a second token. The first was kept and the run was stopped.",
        "Ask the service owner to investigate. Do not change the registry."),
    "TOKEN_REGISTRY_CONFLICT": (
        "The token registry links a patient to another identity. The run was stopped.",
        "Investigate the assignment. Do not change the registry."),
    "TOKEN_PUBLICATION_BLOCKED": (
        "Work did not start or finish, because patient tokens are not settled.",
        "Resolve the assignment under investigation, or the failure that stopped the run."),
    "VALIDATION_ENGINE_ERROR": (
        "The rows could not be validated. None of them was accepted.",
        "Report the fault. The rows are read again in the next run."),
    "IDENTITY_CHECK_FAILED": (
        "EHR-ID uniqueness could not be checked. No patient was accepted without it.",
        "Check the identity registry and its key, then run again."),
    "RECORDS_QUARANTINED": (
        "Records were rejected and are in quarantine.",
        "Correct them in the source. The new version is then checked."),
    "RETENTION_REVIEW_REQUIRED": (
        "Records have been in quarantine for longer than the review period.",
        "Review them. Nothing is deleted automatically."),
    "QUARANTINE_LIMIT_EXCEEDED": (
        "Records reached the token retry limit. They are still in quarantine.",
        "Find out why their patients have no token."),
    "DEPENDENCY_FAILED": (
        "The table is blocked because a table it depends on failed.",
        "Resolve the failed table first."),
    "DEPENDENCY_NOT_READY": (
        "A table it depends on, or its patient tokens, did not finish.",
        "None if the window closed. Otherwise check the prerequisite."),
}
_OTHER = ("The table could not be extracted.", "Check the source and the error code.")


@dataclass(frozen=True)
class RunReport:
    run: RunContext
    tables: Mapping[str, TableResult]      # every configured table
    alerts: tuple[Alert, ...]
    exit_code: int
    token_counts: Mapping[str, float] = field(default_factory=dict)      # for monitoring


class Window:
    def __init__(self, config: WindowConfig) -> None:
        self._start, self._end = config.hours
        self._zone = ZoneInfo(config.timezone)

    def is_open(self, now: datetime) -> bool:
        local: time = now.astimezone(self._zone).time()
        if self._start < self._end:
            return self._start <= local < self._end
        return local >= self._start or local < self._end       # crosses midnight


def run_extraction(config: Config, connect: Callable[[], AbstractContextManager[Connector]],
                   output: Output, state: StateStore, tokens: PatientTokens,
                   identities: IdentityRegistry,
                   now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                   sleep: Callable[[float], None] = clock.sleep) -> RunReport:
    """Extract every table that is ready. `connect` must return a new connector each time."""
    run = RunContext.start(config)
    window = Window(config.source.extraction.window)
    names = config.table_order
    if not window.is_open(now()):
        return _report(run, {name: TableResult(INCOMPLETE) for name in names}, [], now)
    failure = None
    try:
        with connect() as connector:
            schema = check_schema(connector, config, run)
    except SchemaReadError as error:
        failure = error.alert
    if failure:
        code = failure.alert_code
        return _report(run, {name: TableResult(FAILED, code, failure.connector_code)
                             for name in names}, [failure], now)

    services = Services(config, run, schema, output, state, tokens, identities,
                        lambda: window.is_open(now()), now, sleep)
    # F-03 has already raised the alerts for these tables.
    results = {name: TableResult(FAILED if status is Status.FAILED else BLOCKED)
               for name, status in schema.tables.items() if status is not Status.PASSED}
    known = set(results)
    running: dict[Future[TableResult], str] = {}
    with ThreadPoolExecutor(config.source.extraction.max_parallel) as pool:
        while True:
            waiting = [name for name in names
                       if name not in results and name not in running.values()]
            for name in waiting:
                result = _decide(services, name, results)
                if result == "start":
                    running[pool.submit(_extract, services, connect, name)] = name
                elif isinstance(result, TableResult):
                    results[name] = result
            if not running:
                break
            for future in wait(running, return_when=FIRST_COMPLETED).done:
                results[running.pop(future)] = future.result()
    alerts = list(schema.alerts)
    alerts += [_alert(run, name, results[name], now()) for name in names
               if name not in known and results[name].code]
    alerts += [alert for name in names for alert in _notices(run, name, results[name], now())]
    return _report(run, {name: results[name] for name in names}, alerts, now,
                   _token_counts(services))


def _decide(services: Services, name: str,
            results: Mapping[str, TableResult]) -> TableResult | str:
    """Return "start", "wait", or the result of a table that cannot run."""
    table = services.config.classification.tables[name]
    parents = [results[p].status if p in results else None for p in table.depends_on]
    if FAILED in parents or BLOCKED in parents:
        return TableResult(BLOCKED, "DEPENDENCY_FAILED")
    if None in parents:
        return "wait"
    if services.stop.is_set():
        return TableResult(NOT_READY, "TOKEN_PUBLICATION_BLOCKED")
    if NOT_READY in parents:
        return TableResult(NOT_READY, "DEPENDENCY_NOT_READY")
    if INCOMPLETE in parents:
        return TableResult(INCOMPLETE, "DEPENDENCY_NOT_READY")
    if table.patient_key and not table.holds_patients:
        try:
            if not services.tokens.ready(services.run.execution_id):
                return TableResult(NOT_READY, "TOKEN_PUBLICATION_BLOCKED")
        except Exception:          # an unavailable token service stops the table
            return TableResult(FAILED, "TOKEN_LOOKUP_FAILED")
    return "start"


def _token_counts(services: Services) -> Mapping[str, float]:
    try:
        return dict(services.tokens.counts(services.run.execution_id))
    except Exception:                  # monitoring must not change the result of a run
        return {}


def _extract(services: Services, connect: Callable[[], AbstractContextManager[Connector]],
             name: str) -> TableResult:
    try:
        with connect() as connector:
            return extract_table(services, connector, name)
    except ConnectorError as error:
        return TableResult(FAILED, error.code)
    except Exception:              # its text could hold row values, so it is not kept
        return TableResult(FAILED, "UNEXPECTED_ERROR")


def _alert(run: RunContext, name: str, result: TableResult, at: datetime) -> Alert:
    message, action = _TEXT.get(result.code, _OTHER)
    planned = result.status is INCOMPLETE
    severity = ("MEDIUM" if planned else "CRITICAL" if result.code in STOP_RUN_CODES else "HIGH")
    return Alert(result.code, severity, message, run.execution_id,
                 run.config_version, action, name, connector_code=result.cause,
                 change_version=result.checkpoint_version, retry_count=result.retries,
                 recovery_status="RESUMES_NEXT_WINDOW" if planned else "ACTION_REQUIRED",
                 raised_at=at.isoformat())


def _notices(run: RunContext, name: str, result: TableResult, at: datetime) -> list[Alert]:
    """Quarantine alerts. They do not make the table fail."""
    overdue = {"records": result.review_due} if result.review_due else {}
    found = {"RECORDS_QUARANTINED": dict(result.newly_quarantined),
             "RETENTION_REVIEW_REQUIRED": overdue}
    return [Alert(code, "MEDIUM", _TEXT[code][0], run.execution_id, run.config_version,
                  _TEXT[code][1], name, raised_at=at.isoformat(), counts=counts)
            for code, counts in found.items() if counts]


def _report(run: RunContext, results: Mapping[str, TableResult], alerts: list[Alert],
            now: Callable[[], datetime], token_counts: Mapping[str, float] = {}) -> RunReport:
    return RunReport(run, results, tuple(alerts), exit_code(results.values()), token_counts)


def exit_code(results: Iterable[TableResult]) -> int:
    """The most serious failure decides. Invalid configuration (3) stops the run earlier."""
    codes = {code for result in results for code in (result.code, result.cause) if code}
    if codes & _COMMIT_CODES:
        return 5
    if "POSITION_EXPIRED" in codes:
        return 4
    if codes & _SOURCE_CODES:
        return 2
    return int(any(result.status in (FAILED, BLOCKED, NOT_READY) for result in results))
