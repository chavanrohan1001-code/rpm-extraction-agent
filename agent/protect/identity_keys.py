"""F-06, FR-08: the keyed hashes of a patient identity. F-07 will load and protect the secret."""
import hashlib
import hmac
from collections.abc import Mapping, Sequence

from agent.core.interfaces import IdentityKey

_MIN_SECRET_BYTES = 32


class HmacIdentityKeys:
    def __init__(self, secrets: Mapping[str, bytes]) -> None:
        """Takes the secret of each key version, newest first."""
        if not secrets or any(len(secret) < _MIN_SECRET_BYTES for secret in secrets.values()):
            raise ValueError(f"every secret needs at least {_MIN_SECRET_BYTES} bytes")
        self._secrets = dict(secrets)

    def keys(self, organisation_id: str, ehr_id: str) -> Sequence[IdentityKey]:
        return [IdentityKey(version, _hash(secret, "token-lookup", organisation_id, ehr_id),
                            _hash(secret, "token-request", organisation_id, ehr_id))
                for version, secret in self._secrets.items()]


def _hash(secret: bytes, *fields: str) -> str:
    # Each length comes first, so that two different lists of fields never give the same input.
    encoded = [value.encode("utf-8") for value in fields]
    message = b"".join(len(value).to_bytes(8, "big") + value for value in encoded)
    return hmac.new(secret, message, hashlib.sha256).hexdigest()
