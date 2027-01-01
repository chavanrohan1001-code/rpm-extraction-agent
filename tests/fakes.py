"""In-memory stand-ins for the source, output, state, tokens and identity registry."""
import copy
import threading
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from agent.config.loader import ClassificationConfig, Config, SourceConfig, _table_order
from agent.core.errors import ConnectorError, ExtractionError
from agent.core.interfaces import (Change, Column, Reason, TableSchema, TokenResponse,
                                   TokenStatus, Tracking)

OPEN_AT = datetime(2030, 1, 1, 18, 0, tzinfo=timezone.utc)       # 23:30 in Asia/Kolkata
CLOSED_AT = datetime(2030, 1, 1, 6, 0, tzinfo=timezone.utc)
SECRET = "SECRET-VALUE"
EHR = "EHR765"               # every EHR-ID starts with this


def _table(mode, depends_on=(), **actions):
    columns = {"id": "keep", **actions, "note": "encrypt", "isDeleted": "keep"}
    types = {"isDeleted": "boolean", "note": "string(20)", "ehr": "string(10)"}
    table = {"mode": mode, "key": ["id"], "depends_on": list(depends_on), "columns": {
        name: {"type": types.get(name, "integer"), "nullable": name in ("ehr", "person"),
               "class": "operational", "action": action} for name, action in columns.items()}}
    if "ehr" in columns:
        table["columns"]["ehr"]["rules"] = {
            "required": True, "regex": r"^EHR\d{7}$", "unique": True,
            "reasons": {"required": "EHR_MISSING", "regex": "EHR_FORMAT"}}
    return table


TABLES = {
    "zone": _table("full"),
    "device": _table("change_tracking"),
    "person": _table("change_tracking", id="patient_key", ehr="tokenise"),
    "visit": _table("change_tracking", ["person", "zone"], person="patient_key"),
}


TOKENISATION = {
    "implementation": "stand_in", "mapping_file": "state/stand_in/map.json",
    "token_pattern": "^TKN-[0-9a-f]{32}$", "request_timeout_seconds": 10,
    "max_parallel_requests": 4,
    "retry": {"max_attempts": 3, "initial_delay_seconds": 1, "max_delay_seconds": 30,
              "backoff_multiplier": 2, "jitter": 0.2}}


def make_config(batch_rows=2, max_parallel=1, tables=TABLES, max_attempts=2,
                retry_after_minutes=30, sha256="hash"):
    source = SourceConfig.model_validate({
        "environment": "development", "tokenisation": TOKENISATION,
        "source_id": "s", "organisation_id": "o", "connector": "sqlserver",
        "connection": {"server": "localhost", "database": "d", "schema": "dbo", "driver": "x",
                       "authentication": "windows", "encrypt": "mandatory",
                       "validate_certificate": True},
        "extraction": {"batch_rows": batch_rows, "max_parallel": max_parallel,
                       "max_batch_duration_minutes": 15,
                       "window": {"start": "22:00", "end": "04:00", "timezone": "Asia/Kolkata"},
                       "token_retry": {"max_attempts": max_attempts,
                                       "retry_after_minutes": retry_after_minutes}},
        "quarantine": {"review_after_days": 90}, "staging_path": "./staging"})
    classification = ClassificationConfig.model_validate({
        "version": 3, "on_unknown_column": "fail_table", "logical_delete_column": "isDeleted",
        "reason_order": list(Reason), "tables": tables})
    return Config(source, classification, _table_order(classification.tables), sha256)


class Clock:
    def __init__(self, at=OPEN_AT):
        self.at = at
        self.slept = []

    def now(self):
        return self.at

    def forward(self, **amount):
        self.at += timedelta(**amount)


class Source:
    """Tables with net change tracking. Call it to get a connector."""

    def __init__(self, config):
        self.columns = {name: list(table.columns)
                        for name, table in config.classification.tables.items()}
        self.schema = {name: TableSchema({c: Column(spec.type, "native", spec.nullable)
                                          for c, spec in table.columns.items()}, table.key)
                       for name, table in config.classification.tables.items()}
        self.rows = {name: {} for name in self.columns}
        self.changed = {name: {} for name in self.columns}    # id -> (version, first operation)
        self.version = 100
        self.oldest = {name: 0 for name in self.columns}
        self.failures = []              # raised by the next reads
        self.on_read = lambda table: None
        self.connectors = 0
        self.lock = threading.RLock()

    def __call__(self):
        self.connectors += 1
        return Connector(self)

    def put(self, table, id, **values):
        self.version += 1
        new = id not in self.rows[table]
        row = self.rows[table].get(id) or {
            name: SECRET if name == "note" else f"{EHR}{id:04d}" if name == "ehr" else None
            for name in self.columns[table]} | {"id": id, "isDeleted": False}
        self.rows[table][id] = {**row, **values}
        first = self.changed[table].get(id, (0, "I" if new else "U"))[1]
        self.changed[table][id] = (self.version, first)

    def delete(self, table, id):
        self.version += 1
        del self.rows[table][id]
        self.changed[table][id] = (self.version, "I")      # inserted again if it comes back


class Connector:
    def __init__(self, source):
        self.source = source
        self.busy = False

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def describe_schema(self):
        assert not self.busy, "the connection is in use by a snapshot"
        return dict(self.source.schema)

    def version_of(self, position):
        return position["v"]

    @contextmanager
    def snapshot(self, max_seconds):
        assert max_seconds == 900 and not self.busy
        self.busy = True
        try:
            yield Snapshot(self.source)
        finally:
            self.busy = False


class Snapshot:
    def __init__(self, source):
        self.source = source
        with source.lock:
            self.rows_, self.changed, self.version = copy.deepcopy(
                (source.rows, source.changed, source.version))

    def _read(self, table):
        self.source.on_read(table)
        if self.source.failures:
            raise self.source.failures.pop(0)

    def tracking(self, table):
        return Tracking({"v": self.version}, self.version, self.source.oldest[table])

    def require_valid(self, table, position):
        if position["v"] < self.source.oldest[table]:
            raise ConnectorError("POSITION_EXPIRED", table)

    def rows(self, table, after_key, limit):
        self._read(table)
        after = after_key["id"] if after_key else -1
        return [self.rows_[table][i] for i in sorted(self.rows_[table]) if i > after][:limit]

    def changes(self, table, position, after_key, limit):
        self._read(table)
        self.require_valid(table, position)
        after = after_key["id"] if after_key else -1
        found = []
        for id, (version, first) in sorted(self.changed[table].items()):
            if version > position["v"] and id > after:
                row = self.rows_[table].get(id)
                found.append(Change(first if row else "D", version, {"id": id}, row))
        return found[:limit]

    def row(self, table, key):
        self._read(table)
        return self.rows_[table].get(key["id"])


class Faults:
    """Raises once at a named point, before or after the operation takes effect."""

    def __init__(self):
        self.at = {}

    def check(self, point):
        if point in self.at:
            raise self.at.pop(point)


class Output(Faults):
    def __init__(self):
        super().__init__()
        self.staged = {}
        self.committed = {}             # table -> {(id, version): record}
        self.log = []

    def stage(self, unit, records):
        self.check("stage")
        self.staged.setdefault(unit.unit_id, []).extend(records)

    def validate(self, unit, record_count):
        self.check("validate")
        assert len(self.staged[unit.unit_id]) == record_count

    def commit(self, unit):
        self.check("commit")
        records = self.staged.pop(unit.unit_id)
        self.log.append((unit.table, [r.record_key["id"] for r in records]))
        self.committed.setdefault(unit.table, {}).update(
            {(r.record_key["id"], r.change_version): r for r in records})
        self.check("after commit")

    def publish(self, unit):
        self.check("publish")
        records = self.staged.pop(unit.unit_id)
        self.committed[unit.table] = {(r.record_key["id"], None): r for r in records}

    def discard(self, unit):
        self.staged.pop(unit.unit_id, None)

    def current(self, table):
        """The latest record of each key, as a reader of the output would see it."""
        latest = {}
        for (id, version), record in self.committed.get(table, {}).items():
            if id not in latest or version > latest[id].change_version:
                latest[id] = record
        return {id: r.row for id, r in latest.items() if r.row is not None}


class State(Faults):
    def __init__(self):
        super().__init__()
        self.tables = {}
        self.held = {}
        self.quarantined = {}
        self.history = []
        self.keys = {}                  # table -> accepted keys
        self.audits = []

    def load(self, table):
        self.check("load")
        return self.tables.get(table)

    def save(self, table, expected, new):
        self.check("save")
        if self.tables.get(table) != expected:
            raise ExtractionError("CHECKPOINT_CONFLICT", table)
        self.tables[table] = new

    @contextmanager
    def lease(self, table, owner):
        self.check("lease")
        if table in self.held:
            raise ExtractionError("CHECKPOINT_CONFLICT", table)
        self.held[table] = owner
        try:
            yield
        finally:
            del self.held[table]

    def quarantine(self, table):
        return [r for (t, _), r in self.quarantined.items() if t == table
                and r.status != "RESOLVED"]

    def save_quarantine(self, records, attempts):
        self.check("quarantine")
        self.quarantined.update({(r.table, r.key["id"]): r for r in records})
        self.history.extend(attempts)

    def held_patients(self, table, patient_ids):
        self.check("held")
        return {r.key["id"] for r in self.quarantine(table)} & set(patient_ids)

    def replace_accepted(self, table, keys):
        self.check("accepted keys")
        self.keys[table] = set(keys)

    def update_accepted(self, table, added, removed):
        self.check("accepted keys")
        if table in self.keys:
            self.keys[table] = (self.keys[table] | set(added)) - set(removed)

    def accepted(self, table, keys):
        return self.keys[table] & set(keys)

    def record_audit(self, audit):
        self.check("audit")
        self.audits.append(audit)


class Tokens:
    """Gives every patient a token, except those in `missing`. F-06 tests use TokenIssuer."""

    def __init__(self):
        self.missing = set()
        self.is_ready = True
        self.error = None

    def ready(self, execution_id):
        if self.error:
            raise self.error
        return self.is_ready

    def existing(self, patient_ids):
        if self.error:
            raise self.error
        return set(patient_ids) - self.missing

    def issue(self, execution_id, ehr_ids):
        if self.error:
            raise self.error

    def counts(self, execution_id):
        return {}


class Identities(Faults):
    """Keeps EHR-IDs as they are; the real registry stores a keyed hash."""

    def __init__(self):
        super().__init__()
        self.owners = {}
        self.lock = threading.Lock()

    def _conflict(self, patient, ehr):
        owner = self.owners.get(ehr)
        if owner == patient:
            return None
        if owner is not None:
            return Reason.EHR_DUPLICATE
        return Reason.IDENTITY_CONFLICT if patient in self.owners.values() else None

    def check(self, ehr_ids):
        Faults.check(self, "check")
        found = {patient: self._conflict(patient, ehr) for patient, ehr in ehr_ids.items()}
        return {patient: reason for patient, reason in found.items() if reason}

    def register(self, ehr_ids):
        Faults.check(self, "register")
        conflicts = {}
        with self.lock:
            for patient, ehr in ehr_ids.items():
                reason = self._conflict(patient, ehr)
                if reason:
                    conflicts[patient] = reason
                else:
                    self.owners[ehr] = patient
        return conflicts


class Service:
    """A tokenisation service that keeps its promises, unless `answer` is replaced."""

    def __init__(self):
        self.tokens = {}                # (organisation, EHR-ID) -> token
        self.requests = []
        self.failures = []              # raised by the next requests, before a token is issued
        self.lost = []                  # raised after the token was issued
        self.answer = lambda request, response: response
        self.lock = threading.Lock()

    def token_for(self, request):
        with self.lock:
            self.requests.append(request)
            if self.failures:
                raise self.failures.pop(0)
            token = self.tokens.setdefault((request.organisation_id, request.ehr_id),
                                           f"TKN-{len(self.tokens) + 1:032x}")
            if self.lost:
                raise self.lost.pop(0)
        return self.answer(request, TokenResponse(token, request.correlation_id, "ISSUED", "1"))


class Registry(Faults):
    def __init__(self):
        super().__init__()
        self.assignments = {}           # reference -> assignment
        self.patients = {}              # (source, patient) -> reference
        self.audits = []
        self.results = {}               # entry ID -> what the write returned
        self.lock = threading.RLock()

    def _write(self, point, audit, work):
        with self.lock:
            self.check(point)
            if audit.entry_id not in self.results:
                self.results[audit.entry_id] = work()
                self.audits.append(audit)
            self.check("after " + point)
            return self.results[audit.entry_id]

    def _conflict(self, reference, code):
        self.assignments[reference] = replace(self.assignments[reference],
                                              status=TokenStatus.UNDER_INVESTIGATION)
        return code

    def find(self, organisation_id, lookup_keys):
        self.check("find")
        with self.lock:
            return {a.lookup_key: a for a in self.assignments.values()
                    if a.organisation_id == organisation_id and a.lookup_key in lookup_keys}

    def links(self, source_id, patient_ids):
        with self.lock:
            return {p: self.assignments[self.patients[source_id, p]] for p in patient_ids
                    if (source_id, p) in self.patients}

    def prepare(self, new):
        self.check("prepare")
        with self.lock:
            for key, (assignment, audit) in new.items():
                if not self.find(assignment.organisation_id, {key}):
                    self.assignments[assignment.reference] = assignment
                    self.audits.append(audit)
            return {key: self.find(a.organisation_id, {key})[key] for key, (a, _) in new.items()}

    def activate(self, reference, token, service_version, source_id, patient_id, audit):
        def work():
            current = self.assignments[reference]
            if current.status is TokenStatus.UNDER_INVESTIGATION:
                return "TOKEN_PUBLICATION_BLOCKED"
            if current.token not in (None, token):
                return self._conflict(reference, "TOKEN_MISMATCH")
            if any(a.token == token for r, a in self.assignments.items() if r != reference):
                return self._conflict(reference, "TOKEN_COLLISION")
            if self.patients.setdefault((source_id, patient_id), reference) != reference:
                return self._conflict(reference, "TOKEN_REGISTRY_CONFLICT")
            self.assignments[reference] = replace(
                current, status=TokenStatus.ACTIVE, token=token, service_version=service_version)
        return self._write("activate", audit, work)

    def link(self, reference, source_id, patient_id, audit):
        def work():
            if self.patients.setdefault((source_id, patient_id), reference) != reference:
                return self._conflict(reference, "TOKEN_REGISTRY_CONFLICT")
        return self._write("link", audit, work)

    def investigate(self, reference, audit):
        self._write("investigate", audit, lambda: self._conflict(reference, None))

    def status_counts(self, organisation_id):
        self.check("status")
        with self.lock:
            found = [a.status for a in self.assignments.values()
                     if a.organisation_id == organisation_id]
        return {status: found.count(status) for status in TokenStatus}

    def record(self, audit):
        self._write("record", audit, lambda: None)
