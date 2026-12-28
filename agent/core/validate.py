"""F-05: check one row against the types and rules in the YAML.

Nothing here reads a service or converts a value. Checks that need a lookup (held patients,
tokens, references and EHR-ID uniqueness) are in pipeline.py.
"""
import math
import re
from collections.abc import Collection, Sequence
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

from agent.config.loader import ColumnConfig, TableConfig
from agent.core.interfaces import Reason, Row

_WHOLE = {"tinyint": (0, 2**8 - 1), "short": (-2**15, 2**15 - 1),
          "integer": (-2**31, 2**31 - 1), "long": (-2**63, 2**63 - 1)}


def unusable(table: TableConfig, row: Row) -> Reason | None:
    """Check types and nulls. Other rules need usable values, so this comes before them."""
    for name, column in table.columns.items():
        value = row[name]
        if value is None and not column.nullable:
            if column.rules.required:
                return _reason(column, "required")
            return Reason.VALIDATION_FAILED
        if value is not None and not has_type(column.type, value):
            return Reason.VALIDATION_FAILED
    return None


def broken_rules(table: TableConfig, row: Row) -> set[Reason]:
    """The reason of every rule that a row with usable values breaks."""
    found = set()
    for name, column in table.columns.items():
        value, rules = row[name], column.rules
        if value is None or (isinstance(value, str) and not value.strip()):
            if rules.required:
                found.add(_reason(column, "required"))
                continue               # a missing value has no format to check
        if value is None:
            continue
        # ASCII, so that \d does not accept digits of other scripts. The whole value must match,
        # because $ alone would accept a trailing line break.
        if rules.regex is not None and not re.fullmatch(rules.regex, value, re.ASCII):
            found.add(_reason(column, "regex"))
        if ((rules.min is not None and value < rules.min)
                or (rules.max is not None and value > rules.max)):
            found.add(_reason(column, "range"))
    return found


def first(order: Sequence[Reason], found: Collection[Reason]) -> Reason | None:
    return next((reason for reason in order if reason in found), None)


def has_type(kind: str, value: Any) -> bool:
    """Whether a value that is not null has a general column type. Nothing is converted."""
    base, _, size = kind.rstrip(")").partition("(")
    if base == "boolean":
        return type(value) is bool
    if base in _WHOLE:
        low, high = _WHOLE[base]
        return type(value) is int and low <= value <= high      # a bool is not a number here
    if base == "decimal":
        return type(value) is Decimal and _fits(value, *map(int, size.split(",")))
    if base in ("float", "double"):
        return type(value) is float and math.isfinite(value)
    if base in ("string", "unicode_string", "fixed_string", "fixed_unicode_string"):
        return type(value) is str and (size == "max" or len(value) <= int(size))
    if base == "date":
        return type(value) is date                               # a datetime is also a date
    if base == "time":
        return type(value) is time
    if base in ("datetime", "datetime_offset"):
        return (type(value) is datetime
                and (value.utcoffset() is not None) == (base == "datetime_offset"))
    if base == "rowversion":
        return type(value) is bytes and len(value) == 8
    raise ValueError("a type without a check")                   # stops the table


def _fits(value: Decimal, precision: int, scale: int) -> bool:
    if not value.is_finite():
        return False
    _, digits, exponent = value.as_tuple()
    if exponent < -scale:
        return False
    return value == 0 or len(digits) + exponent <= precision - scale


def _reason(column: ColumnConfig, rule: str) -> Reason:
    return column.rules.reasons.get(rule, Reason.VALIDATION_FAILED)
