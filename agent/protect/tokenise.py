"""F-06: Tokeniser implementations. The client for the production service waits for OD-06.

StandInTokeniser is for synthetic data in development. Its file holds EHR-IDs in plaintext, the
project's only exception to the rule against that. agent/config/loader.py refuses it elsewhere.
"""
import json
import os
import re
import secrets
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Lock

from agent.core.errors import ExtractionError
from agent.core.interfaces import TokenRequest, TokenResponse

_TOKEN = re.compile(r"TKN-[0-9a-f]{32}")
_LOCK_SECONDS = 10.0
Mapping = dict[str, dict[str, str]]    # organisation -> EHR-ID -> token


class StandInTokeniser:
    """Random tokens, kept in a file so that they stay the same between development runs."""

    def __init__(self, mapping_file: Path, lock_seconds: float = _LOCK_SECONDS) -> None:
        self._file = mapping_file
        self._lock_seconds = lock_seconds
        self._lock = Lock()

    def token_for(self, request: TokenRequest) -> TokenResponse:
        token = None
        try:
            with self._lock, self._file_lock():
                token = self._token(request.organisation_id, request.ehr_id)
        except (OSError, ValueError):  # their text can quote the file, so it is not kept
            pass
        if token is None:              # never start again with an empty file: tokens would change
            raise ExtractionError("TOKEN_SERVICE_UNAVAILABLE")
        return TokenResponse(token, request.correlation_id, "ISSUED", "stand-in/1")

    def _token(self, organisation_id: str, ehr_id: str) -> str:
        mapping = self._read()
        patients = mapping.setdefault(organisation_id, {})
        if ehr_id not in patients:
            patients[ehr_id] = f"TKN-{secrets.token_hex(16)}"
            self._replace(mapping)     # on disk before the token is returned
        return patients[ehr_id]

    def _read(self) -> Mapping:
        try:
            mapping = json.loads(self._file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        if not (isinstance(mapping, dict)
                and all(isinstance(patients, dict) for patients in mapping.values())):
            raise ValueError("damaged")
        tokens = [token for patients in mapping.values() for token in patients.values()]
        if (not all(isinstance(token, str) and _TOKEN.fullmatch(token) for token in tokens)
                or len(set(tokens)) != len(tokens)):
            raise ValueError("damaged")
        return mapping

    def _replace(self, mapping: Mapping) -> None:
        # One fixed name, so that a crash leaves at most one file, which the next write replaces.
        temporary = self._file.with_name(self._file.name + ".tmp")
        with open(_open_private(temporary, os.O_TRUNC), "w", encoding="utf-8") as file:
            json.dump(mapping, file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, self._file)

    @contextmanager
    def _file_lock(self) -> Iterator[None]:
        """Keep out other processes. The operating system releases it if this one stops."""
        self._file.parent.parent.mkdir(parents=True, exist_ok=True)
        try:
            # For this account only. Python applies 0o700 on Windows too (3.11.10 and 3.12.4 on),
            # and files made inside inherit it there.
            os.mkdir(self._file.parent, 0o700)
        except FileExistsError:
            pass
        handle = _open_private(self._file.with_name(self._file.name + ".lock"))
        try:
            give_up = time.monotonic() + self._lock_seconds
            while not _try_lock(handle):
                if time.monotonic() >= give_up:
                    raise OSError("the mapping file is in use")
                time.sleep(0.01)
            try:
                yield
            finally:
                _unlock(handle)
        finally:
            os.close(handle)


def _open_private(path: Path, flags: int = 0) -> int:
    return os.open(path, os.O_RDWR | os.O_CREAT | flags, 0o600)


if os.name == "nt":
    import msvcrt

    def _try_lock(handle: int) -> bool:
        try:
            msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False

    def _unlock(handle: int) -> None:
        os.lseek(handle, 0, os.SEEK_SET)
        msvcrt.locking(handle, msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _try_lock(handle: int) -> bool:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    def _unlock(handle: int) -> None:
        fcntl.flock(handle, fcntl.LOCK_UN)
