"""
cogno_gateway.rooms.lock — a call that found the room busy is COUNTED, never lost.

A room answers one turn at a time: the host takes the room's lock before a turn, and a call that does
not get it in time stays silent. Silence is the right answer for the room and the wrong one for whoever
measures it, so :func:`count_room_busy` hands the fact to the host's own books: ``on_usage`` (a ledger
line that costs nothing) and ``on_turn`` (the event every other exit of a turn records). The lock itself
is not here; this module only ever hears that it was not taken.
"""

from __future__ import annotations

import inspect
import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional, Union

from cogno_gateway.rooms._numbers import finite

__all__ = ["RoomBusy", "count_room_busy"]

log = logging.getLogger(__name__)


@dataclass(frozen=True, repr=False)
class RoomBusy:
    """One call that found its room busy. ``waited_ms`` is ``None`` when it was not measured, never 0.
    Its ``repr`` has no id."""

    tenant_id: str
    session_id: str
    identity_id: str
    waited_ms: "Optional[float]"

    def __repr__(self) -> str:
        return f"RoomBusy(waited_ms={self.waited_ms})"


#: What the host does with a :class:`RoomBusy`; it may be a coroutine function.
BusyHook = Callable[[RoomBusy], Union[Awaitable[Any], Any]]


def _measured(value: Any) -> "Optional[float]":
    waited = finite(value)
    return None if waited is None or waited < 0 else waited


async def count_room_busy(*, tenant_id: str, session_id: str, identity_id: str, waited_ms: float,
                          on_usage: "Optional[BusyHook]", on_turn: "Optional[BusyHook]") -> None:
    """Log the busy call and hand it to each hook. Neither hook has a default: a host that keeps no book
    says ``None``. Never raises, and a hook that fails does not take the other with it: the call is
    already silence."""
    tenant, session, person = ("" if i is None else str(i) for i in (tenant_id, session_id, identity_id))
    busy = RoomBusy(tenant_id=tenant, session_id=session, identity_id=person, waited_ms=_measured(waited_ms))
    log.info("event=group_room_lock_timeout waited_ms=%s",
             "none" if busy.waited_ms is None else int(busy.waited_ms))
    for book, hook in (("usage", on_usage), ("turn", on_turn)):
        if hook is None:
            continue
        try:
            answer = hook(busy)
            if inspect.isawaitable(answer):
                await answer
        except Exception as exc:  # noqa: BLE001 — a count never costs the call more than it did
            log.warning("event=group_room_busy_record_failed book=%s error=%s", book,
                        type(exc).__name__)
