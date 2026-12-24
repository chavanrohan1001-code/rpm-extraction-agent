"""Coded errors shared by the pipeline and its replaceable parts."""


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
