"""Every ceiling is the host's: none has a default, and none takes a number that is no ceiling."""

from __future__ import annotations

import dataclasses

import pytest

from cogno_gateway.rooms.live.limits import DAY_S, HOUR_S, LiveLimits
from tests.unit.live_fakes import live

NAMES = [f.name for f in dataclasses.fields(LiveLimits)]
SPANS = {"turn_limit_s", "cancel_grace_s", "clock_skew_s"}


def test_no_ceiling_has_a_default():
    assert len(NAMES) == 16
    for f in dataclasses.fields(LiveLimits):
        assert f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING, f.name
    with pytest.raises(TypeError):
        LiveLimits()
    assert (HOUR_S, DAY_S) == (3600, 86400)


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("bad", [-1, float("nan"), float("inf"), 10**400, None, True, "5"],
                         ids=["negative", "nan", "inf", "huge", "none", "bool", "text"])
def test_a_number_that_is_no_ceiling_is_refused(name, bad):
    with pytest.raises(ValueError) as told:
        live(**{name: bad})
    assert name in str(told.value)


@pytest.mark.parametrize("name", NAMES)
def test_zero_is_a_skew_and_no_ceiling(name):
    if name == "clock_skew_s":
        assert live(clock_skew_s=0).clock_skew_s == 0
        return
    with pytest.raises(ValueError):
        live(**{name: 0})


@pytest.mark.parametrize("name", [n for n in NAMES if n not in SPANS])
def test_a_count_and_a_ttl_are_whole(name):
    with pytest.raises(ValueError):
        live(**{name: 7.5})


def test_a_span_of_the_turn_may_be_a_fraction():
    assert live(turn_limit_s=0.5, cancel_grace_s=0.25, clock_skew_s=1.5).turn_limit_s == 0.5


def test_the_open_question_window_may_not_be_inside_out():
    assert live(open_question_from_s=300, open_question_until_s=300).open_question_from_s == 300
    with pytest.raises(ValueError):
        live(open_question_from_s=301, open_question_until_s=300)


def test_a_ceiling_is_not_raised_afterwards():
    with pytest.raises(dataclasses.FrozenInstanceError):
        live().daily_cap = 99
