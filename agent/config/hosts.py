"""The one test for a local development server, shared by the loader and the connectors."""
import re

_LOCALHOST = re.compile(r"localhost(\\[\w$]+)?(,\d+)?", re.IGNORECASE)


def is_localhost(server: str) -> bool:
    return _LOCALHOST.fullmatch(server) is not None
