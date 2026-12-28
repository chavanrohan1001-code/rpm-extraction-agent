"""F-05: checks on one row, without any service."""
from datetime import date, datetime, time, timezone
from decimal import Decimal

import pytest

from agent.config.loader import TableConfig
from agent.core.interfaces import Reason
from agent.core.validate import broken_rules, first, has_type, unusable

NOW = datetime(2030, 1, 1, 10, 30)
UTC = NOW.replace(tzinfo=timezone.utc)


@pytest.mark.parametrize("kind, good, bad", [
    ("boolean", [True, False], [1, 0, "yes", "true"]),
    ("tinyint", [0, 255], [-1, 256, True]),
    ("short", [-2**15, 2**15 - 1], [2**15, 1.0]),
    ("integer", [7, -2**31, 2**31 - 1], ["seven", "7", 7.5, 7.0, True, 2**31, Decimal(7)]),
    ("long", [2**63 - 1], [2**63]),
    ("decimal(5,2)", [Decimal("123.45"), Decimal("-0.10"), Decimal("0.00"), Decimal("1E+2")],
     [Decimal("1234.5"), Decimal("1.234"), Decimal("NaN"), Decimal("Infinity"), 1.5, 1]),
    ("float", [1.5], [1, float("nan"), float("inf"), "1.5"]),
    ("double", [0.0], [Decimal(1), float("-inf")]),
    ("string(3)", ["", "abc"], ["abcd", 1, b"abc"]),
    ("unicode_string(max)", ["x" * 10000], [None.__class__]),
    ("fixed_string(3)", ["ab "], ["abcd"]),
    ("fixed_unicode_string(3)", ["abc"], ["abcd"]),
    ("date", [date(2030, 1, 1)], [NOW, "2030-01-01"]),
    ("time(0)", [time(1, 2)], [NOW, "01:02"]),
    ("datetime(0)", [NOW], [UTC, date(2030, 1, 1), "2030-01-01T10:30:00"]),
    ("datetime_offset(7)", [UTC], [NOW]),
    ("rowversion", [b"\0" * 8], [b"\0" * 7, "00000000"]),
])
def test_ac02_values_are_checked_without_conversion(kind, good, bad):
    assert [value for value in good if not has_type(kind, value)] == []
    assert [value for value in bad if has_type(kind, value)] == []


def table(**columns):
    return TableConfig.model_validate({
        "mode": "full", "key": [next(iter(columns))], "depends_on": [], "columns": {
            name: {"class": "clinical", "action": "keep", "nullable": True, **column}
            for name, column in columns.items()}})


SEVERITY = {"type": "integer", "rules": {"required": True, "min": 1, "max": 10,
                                         "reasons": {"range": "SEVERITY_RANGE"}}}
ZONE = {"type": "string(40)", "rules": {"required": True,
                                        "reasons": {"required": "TIMEZONE_MISSING"}}}
CODE = {"type": "string(20)", "rules": {"regex": r"^EHR\d{7}$",
                                        "reasons": {"regex": "EHR_FORMAT"}}}


@pytest.mark.parametrize("value, found", [
    (1, set()), (10, set()), (0, {Reason.SEVERITY_RANGE}), (11, {Reason.SEVERITY_RANGE}),
    (None, {Reason.VALIDATION_FAILED})])
def test_ac03_range_includes_its_limits(value, found):
    assert broken_rules(table(a=SEVERITY), {"a": value}) == found


@pytest.mark.parametrize("value", [None, "", "  \t"])
def test_ac03_required_value_is_missing(value):
    assert broken_rules(table(a=ZONE), {"a": value}) == {Reason.TIMEZONE_MISSING}


@pytest.mark.parametrize("value, good", [
    ("EHR1234567", True), (None, True), ("EHR123456", False), ("ehr1234567", False),
    ("EHR1234567\n", False), (" EHR1234567", False), ("", False),
    ("EHR\u0661\u0662\u0663\u0664\u0665\u0666\u0667", False)])
def test_ac03_whole_value_must_match_the_format(value, good):
    assert broken_rules(table(a=CODE), {"a": value}) == (set() if good else {Reason.EHR_FORMAT})


def test_every_broken_rule_is_found():
    row = {"a": 15, "b": None, "c": "x"}
    assert broken_rules(table(a=SEVERITY, b=ZONE, c=CODE), row) == {
        Reason.SEVERITY_RANGE, Reason.TIMEZONE_MISSING, Reason.EHR_FORMAT}


@pytest.mark.parametrize("column, value, reason", [
    ({"type": "integer"}, None, None),
    ({"type": "integer", "nullable": False}, None, Reason.VALIDATION_FAILED),
    ({**ZONE, "nullable": False}, None, Reason.TIMEZONE_MISSING),
    ({"type": "integer"}, "seven", Reason.VALIDATION_FAILED),
    (SEVERITY, "seven", Reason.VALIDATION_FAILED),
    ({"type": "integer", "action": "drop"}, "seven", Reason.VALIDATION_FAILED),
])
def test_fr04_types_and_nulls(column, value, reason):
    assert unusable(table(a=column), {"a": value}) is reason


def test_ac09_ac10_order_decides_the_reason():
    found = {Reason.VALIDATION_FAILED, Reason.SEVERITY_RANGE}
    assert first(list(Reason), found) is Reason.SEVERITY_RANGE
    assert first(list(Reason)[::-1], found) is Reason.VALIDATION_FAILED
    assert first(list(Reason), set()) is None
