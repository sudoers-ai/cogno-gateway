"""Reading a number somebody else gave: a limit, a time, a span. Refused cleanly, never «unlimited»."""

from __future__ import annotations

import math
from typing import Any, Optional

#: The most a whole limit may ask for: what an ``EXPIRE`` takes everywhere, and far past any use.
MOST = 2 ** 31 - 1


# The same answer as `cogno_homeo.vocabulary.figures.finite`.
def finite(value: Any) -> "Optional[float]":
    """``value`` as a finite float, or ``None``: a bool, text, NaN, an infinity and a whole number too
    long for a float are not one."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def whole(value: Any, name: str) -> int:
    """``value`` as a limit: a whole number from 1 to :data:`MOST`, or a refusal that names it."""
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MOST:
        raise ValueError(f"{name} must be a whole number of at least 1")
    return value


def positive(value: Any, name: str) -> float:
    """``value`` as a finite number above zero, or a refusal that names it."""
    number = finite(value)
    if number is None or number <= 0:
        raise ValueError(f"{name} must be a finite number above 0")
    return number
