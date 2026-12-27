"""Coded errors shared by the pipeline and its replaceable parts."""
from collections.abc import Sequence


class ConfigError(Exception):
    """Configuration that cannot be used. Problems name fields and tables, never values."""

    def __init__(self, code: str, problems: Sequence[str]) -> None:
        self.code = code
        self.problems = tuple(problems)
        super().__init__(f"{code} {'; '.join(self.problems)}")


class ExtractionError(Exception):
    """An extraction failure described only by codes. `cause` is the code behind it, if any."""

    def __init__(self, code: str, table: str | None = None, *, cause: str | None = None,
                 retryable: bool = False) -> None:
        self.code = code
        self.table = table
        self.cause = cause
        self.retryable = retryable
        super().__init__(" ".join([code, *([f"table={table}"] if table else []),
                                   *([f"cause={cause}"] if cause else [])]))


class ConnectorError(Exception):
    """A source failure described only by codes.

    Driver text is never included, because it can contain row values.
    """

    def __init__(self, code: str, table: str | None = None, *,
                 sqlstate: str | None = None, retryable: bool = False) -> None:
        self.code = code
        self.table = table
        self.sqlstate = sqlstate
        self.retryable = retryable
        parts = [code]
        if table:
            parts.append(f"table={table}")
        if sqlstate:
            parts.append(f"sqlstate={sqlstate}")
        super().__init__(" ".join(parts))
