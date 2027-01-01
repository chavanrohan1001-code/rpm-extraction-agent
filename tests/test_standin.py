"""F-06, FR-11: the development stand-in, and FR-08: the keyed hashes."""
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

from agent.core.errors import ExtractionError
from agent.core.interfaces import TokenRequest
from agent.protect.identity_keys import HmacIdentityKeys
from agent.protect.tokenise import _TOKEN, StandInTokeniser

EHR = "EHR0000100"


@pytest.fixture
def path(tmp_path):
    return tmp_path / "state" / "stand_in" / "map.json"


def ask(stand_in, organisation="ORG-01", ehr=EHR):
    return stand_in.token_for(TokenRequest(organisation, ehr, "key", "c1"))


def test_ac02_ac03_token_is_random_and_survives_a_restart(path, tmp_path):
    response = ask(StandInTokeniser(path))
    assert _TOKEN.fullmatch(response.token) and response.correlation_id == "c1"
    assert ask(StandInTokeniser(path)).token == response.token
    assert ask(StandInTokeniser(tmp_path / "state" / "other" / "map.json")
               ).token != response.token


def test_ac04_organisations_and_patients_have_their_own_tokens(path):
    stand_in = StandInTokeniser(path)
    assert len({ask(stand_in, o, e).token for o in ("ORG-01", "ORG-02")
                for e in (EHR, "EHR0000200")}) == 4


@pytest.mark.parametrize("content", [
    "", "{", "[]", '{"ORG-01": []}', '{"ORG-01": {"EHR0000100": "x"}}',
    '{"ORG-01": {"EHR0000100": null}}', "\udcff",
    '{"a": {"b": "TKN-%s", "c": "TKN-%s"}}' % ("0" * 32, "0" * 32)])
def test_fr11_damaged_file_is_refused_and_kept(path, content):
    ask(StandInTokeniser(path), ehr="EHR0000200")
    damaged = content.encode("utf-8", "surrogateescape")
    path.write_bytes(damaged)
    with pytest.raises(ExtractionError) as caught:
        ask(StandInTokeniser(path))
    assert (caught.value.code, caught.value.retryable) == ("TOKEN_SERVICE_UNAVAILABLE", False)
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert path.read_bytes() == damaged


def test_fr11_failed_write_returns_no_token(path, monkeypatch):
    def fail(*_):
        raise OSError(EHR)
    stand_in = StandInTokeniser(path)
    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(ExtractionError) as caught:
        ask(stand_in)
    assert EHR not in str(caught.value) and not path.exists()


def test_fr11_concurrent_requests_lose_nothing(path):
    stand_ins = [StandInTokeniser(path) for _ in range(4)]      # as separate processes would
    with ThreadPoolExecutor(8) as pool:
        tokens = list(pool.map(lambda n: ask(stand_ins[n % 4], ehr=f"EHR{n // 4:07d}").token,
                               range(40)))
    assert len(set(tokens)) == 10
    assert all(len(set(tokens[n:n + 4])) == 1 for n in range(0, 40, 4))


def test_fr11_lock_held_by_another_gives_up(path):
    holder = StandInTokeniser(path)
    with holder._file_lock(), pytest.raises(ExtractionError):
        ask(StandInTokeniser(path, lock_seconds=0.05))
    assert ask(holder).token


def test_fr11_files_are_for_this_account_only(path):
    ask(StandInTokeniser(path))
    if sys.platform != "win32":
        assert path.stat().st_mode & 0o077 == 0 and path.parent.stat().st_mode & 0o077 == 0
        return
    # Well-known groups by SID, because their names are translated.
    for sid in ("S-1-1-0", "S-1-5-11", "S-1-5-32-545"):        # everyone, signed-in, users
        found = subprocess.run(["icacls", str(path.parent), "/findsid", f"*{sid}", "/T"],
                               capture_output=True, text=True).stdout
        assert path.name not in found and "SID Found" not in found


SECRETS = {"2": b"b" * 32, "1": b"a" * 32}


def test_fr08_hashes_are_stable_and_separate():
    keys = HmacIdentityKeys(SECRETS).keys("ORG-01", EHR)
    assert keys == HmacIdentityKeys(SECRETS).keys("ORG-01", EHR)
    assert [key.version for key in keys] == ["2", "1"]
    assert len({value for key in keys for value in (key.lookup, key.idempotency)}) == 4
    assert keys[0].lookup not in repr(keys) and keys[0].idempotency not in repr(keys)


def test_fr08_fields_cannot_run_into_each_other():
    keys = HmacIdentityKeys(SECRETS)
    assert keys.keys("ORG-1", "1E")[0].lookup != keys.keys("ORG-11", "E")[0].lookup


@pytest.mark.parametrize("secrets", [{}, {"1": b"short"}])
def test_fr08_weak_secret_is_refused(secrets):
    with pytest.raises(ValueError) as caught:
        HmacIdentityKeys(secrets)
    assert "short" not in str(caught.value)
