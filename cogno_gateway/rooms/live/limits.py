"""
cogno_gateway.rooms.live.limits — how often a bot may speak unasked, and for how long it stays quiet.

Every number is the host's. There is no default to inherit, so nothing here lets a bot speak twice because
somebody left a field out.
"""

from __future__ import annotations

from dataclasses import dataclass, fields

from cogno_gateway.rooms._numbers import finite, positive, whole

__all__ = ["DAY_S", "HOUR_S", "LiveLimits"]

HOUR_S = 3600
DAY_S = 24 * HOUR_S

_SPANS = frozenset({"turn_limit_s", "cancel_grace_s"})


@dataclass(frozen=True)
class LiveLimits:
    """Every ceiling of the turns nobody asked for, in ONE room: rooms and tenants never share a count.

    **How often.** ``daily_cap`` and ``hourly_cap`` count ATTEMPTS, whatever kind of turn each one was and
    whether anything came of it. The day and the hour start at the first attempt and end :data:`DAY_S` and
    :data:`HOUR_S` later. ``interval_s`` is the least time between two attempts; only a turn that goes on with
    a question the bot itself asked does not wait for it, and that one counts in the day and in the hour like
    any other.

    **What is worth it.** ``min_chars`` is the shortest line. ``window_s`` is what «lately» means: how old
    the bot's own question may be when somebody answers it, and in how long a room must have had
    ``lively_lines`` lines from ``lively_people`` people to be lively. A question nobody answered is picked up
    between ``open_question_from_s`` and ``open_question_until_s``.

    **For how long it is quiet.** ``spoke_s`` after the bot spoke, before it opens a subject again;
    ``team_quiet_s`` after somebody of the team wrote; ``hush_s`` after a member asked it to stop, counted
    from the last request; ``sad_s`` after sad news, counted from the last line that tells it.

    **How long a turn may take.** ``turn_limit_s``, its wait for the room's lock included, and
    ``cancel_grace_s`` more to unwind once it is cancelled. Keep the two together under what a member who
    CALLS the bot waits for that lock.

    **The clock.** ``clock_skew_s`` is how far ahead of this process's clock a line may be stamped. Past it,
    one of the two clocks is wrong, and a time that cannot be trusted is one to be quiet in."""

    daily_cap: int
    hourly_cap: int
    interval_s: int
    min_chars: int
    window_s: int
    lively_lines: int
    lively_people: int
    open_question_from_s: int
    open_question_until_s: int
    spoke_s: int
    team_quiet_s: int
    hush_s: int
    sad_s: int
    turn_limit_s: float
    cancel_grace_s: float
    clock_skew_s: float

    def __post_init__(self) -> None:
        for f in fields(self):
            value = getattr(self, f.name)
            if f.name == "clock_skew_s":
                skew = finite(value)
                if skew is None or skew < 0:
                    raise ValueError("clock_skew_s must be a finite number, not negative")
            elif f.name in _SPANS:
                positive(value, f.name)
            else:
                whole(value, f.name)
        if self.open_question_from_s > self.open_question_until_s:
            raise ValueError("open_question_from_s must not be past open_question_until_s")
