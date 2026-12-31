"""Exact calculations on independent draft and source inputs. No formula evaluation."""

import re
from dataclasses import dataclass
from fractions import Fraction

NUMBER = r"[+\-−]?(?:[0-9]{1,3}(?:,[0-9]{3}){1,7}|[0-9]{1,24})(?:\.[0-9]{1,12})?"
PERCENT = "percent_change"
DIFFERENCE = "absolute_difference"


def value(token):
    if token and re.fullmatch(NUMBER, token):
        return Fraction(token.replace(",", "").replace("−", "-"))
    return None


def unit(label):
    key = label.strip().casefold()
    return {
        "minute": "min",
        "minutes": "min",
        "分钟": "min",
        "seconds": "s",
        "second": "s",
        "秒": "s",
        "kilogram": "kg",
        "kilograms": "kg",
        "公斤": "kg",
        "千克": "kg",
        "people": "people",
        "人": "people",
    }.get(key, key)


@dataclass(frozen=True)
class Inputs:
    baseline: str | None = None
    current: str | None = None
    baseline_unit: str = ""
    current_unit: str = ""


@dataclass(frozen=True)
class Statement:
    operation: str
    claimed: str = ""
    direction: int = 0
    issue: str = ""

    @property
    def precision(self):
        return len(self.claimed.partition(".")[2])


@dataclass(frozen=True)
class Outcome:
    status: str
    reason: str = ""
    computed: str | None = None


def compute(statement, inputs):
    if statement.operation == "none":
        return Outcome("not_applicable")
    if statement.issue:
        return Outcome("not_checkable", statement.issue)
    if statement.operation not in (PERCENT, DIFFERENCE):
        return Outcome("not_checkable", "unsupported_formula")
    if not inputs.baseline or not inputs.current:
        return Outcome("not_checkable", "missing_baseline" if not inputs.baseline else "missing_current")
    if not inputs.baseline_unit or not inputs.current_unit:
        return Outcome("not_checkable", "missing_unit")
    if unit(inputs.baseline_unit) != unit(inputs.current_unit):
        return Outcome("not_checkable", "unit_conflict")
    base, current, expected = map(value, (inputs.baseline, inputs.current, statement.claimed))
    if base is None or current is None or expected is None:
        return Outcome("not_checkable", "invalid_number")
    delta = current - base
    if statement.operation == PERCENT:
        if base <= 0:
            return Outcome("not_checkable", "zero_baseline" if not base else "negative_baseline")
        actual = 100 * delta / base
        if statement.direction:
            if statement.claimed.startswith(("-", "−", "+")) and (statement.direction * expected < 0):
                return Outcome("not_checkable", "direction_conflict")
            expected = statement.direction * abs(expected)
    else:
        if expected < 0:
            return Outcome("not_checkable", "negative_magnitude")
        actual = abs(delta)
    # Fraction.__round__ rounds a rational exactly, including negative half ties.
    scale = 10**statement.precision
    rounded = round(actual * scale)
    digits = str(abs(rounded)).zfill(statement.precision + 1)
    if statement.precision:
        digits = digits[: -statement.precision] + "." + digits[-statement.precision :]
    rendered = ("-" if rounded < 0 else "") + digits
    matches = expected * scale == rounded and (not statement.direction or statement.direction * delta >= 0)
    return Outcome("match" if matches else "mismatch", computed=rendered)
