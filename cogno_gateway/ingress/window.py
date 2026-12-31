"""
cogno_gateway.ingress.window — the short wait that joins a burst into one turn.

People write one thought in several messages. Answered one by one, each half costs a turn and gets a reply
that ignores the other. :class:`InboundWindow` holds the first message for a moment, and whatever arrives
from the same person in the meantime joins it.

**It waits for quiet, not for a fixed time.** Each message starts the wait again; a contact who is typing holds
the window open, and one who stops starts the wait from that moment. Three limits bound it: ``wait_s`` of
quiet, ``max_s`` since the last message whatever the typing says, and ``absolute_max_s`` since the first.
A fourth, ``max_messages``, bounds what one turn joins: the message after the last that fits opens a window of
its own.

**Presence moves the deadline and never creates one.** Many channels do not report typing, and a contact may
have turned it off, so its absence means "not known". Those degrade to the plain wait.

**In this process only.** Two replicas keep two windows and join nothing across them: a burst split between
them is answered in halves, and nothing is lost.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Mapping, Optional

from cogno_gateway.ingress.ids import Digest, log_sha

__all__ = ["InboundWindow", "PendingBurst"]

logger = logging.getLogger(__name__)


def seconds(name: str, value: Any) -> float:
    """``value`` as a finite number of seconds, or ``ValueError`` naming the argument. An endless wait is
    not something a configuration may ask for by accident."""
    try:
        number = math.nan if isinstance(value, bool) else float(value)
    except (TypeError, ValueError, OverflowError):
        number = math.nan
    if not math.isfinite(number):
        raise ValueError(f"{name} must be a finite number of seconds")
    return number


@dataclass
class PendingBurst:
    """One conversation's open window: what has arrived, and until when it waits. The times are on the
    window's clock. What people wrote, and the ids it came with, stay out of the ``repr``."""

    texts: list = field(repr=False)          # in the order they arrived
    claims: list = field(repr=False)         # the dedup claims the owner answers for
    deadline: float
    ceiling: float                           # moved by a message, never by typing
    woke: "asyncio.Event" = field(repr=False)
    closed: "asyncio.Event" = field(repr=False)        # set when the owner has left the window
    closing: bool = False                    # somebody is closing it: nothing extends it any more
    hard_ceiling: float = float("inf")       # set once, by the first message
    team_closed: bool = False                # closed by ``fire``: a person of the team answered
    notes: dict = field(default_factory=dict, repr=False)
    notes_at: dict = field(default_factory=dict, repr=False)
    before: "Optional[PendingBurst]" = field(default=None, repr=False)      # full, and its owner still inside

    def keep(self, notes: "Optional[Mapping[str, Any]]", received_at: "Optional[datetime]") -> None:
        """Keep a message's records, in each slot the one whose message ARRIVED last. A message joins when
        its file has been read, and a slow reading can join after a photo that was sent later. With no time
        on one of the two, the one that joins last wins."""
        for slot, note in (notes or {}).items():
            held = self.notes_at.get(slot)
            if held is not None and received_at is not None and received_at < held:
                continue
            self.notes[slot], self.notes_at[slot] = note, received_at


class InboundWindow:
    """The open windows of one process, by conversation key.

    Every limit is the caller's: ``wait_s`` (zero or less turns the window off, and :meth:`collect` then
    returns each text at once), ``max_s`` (never under ``wait_s``), ``absolute_max_s``, and
    ``close_wait_s``, how long :meth:`fire_and_wait` waits for the owner. A value that is not a finite number
    raises ``ValueError``. ``max_messages`` is the most one window joins: with that many it closes, and a
    message that arrives before its owner has left opens the next one. ``None`` leaves only the time to bound
    it.

    ``digest`` writes the conversation key in a log line, because the key ends in the contact's id."""

    def __init__(self, *, wait_s: float, max_s: float, absolute_max_s: float, close_wait_s: float,
                 max_messages: "Optional[int]", digest: Digest,
                 clock: "Optional[Callable[[], float]]" = None) -> None:
        self._wait = max(0.0, seconds("wait_s", wait_s))
        self._max = max(self._wait, seconds("max_s", max_s))
        self._absolute = seconds("absolute_max_s", absolute_max_s)
        self._close_wait = max(0.0, seconds("close_wait_s", close_wait_s))
        if self._absolute <= 0:
            raise ValueError("absolute_max_s must be positive")
        if max_messages is not None and (type(max_messages) is not int or max_messages < 1):
            raise ValueError("max_messages must be a positive integer, or None")
        self._max_messages = max_messages
        self._digest = digest
        self._now: "Callable[[], float]" = clock if clock is not None else lambda: time.monotonic()
        self._open: "dict[str, PendingBurst]" = {}

    @property
    def enabled(self) -> bool:
        return self._wait > 0

    def is_open(self, session_id: str) -> bool:
        """Whether a message of this conversation would join a window (``adopt_only`` of :meth:`collect`)."""
        return self._joinable(session_id) is not None

    def _joinable(self, session_id: str) -> "Optional[PendingBurst]":
        burst = self._open.get(session_id)
        return None if burst is None or self._full(burst) else burst

    def _full(self, burst: PendingBurst) -> bool:
        return self._max_messages is not None and len(burst.texts) >= self._max_messages

    def touch(self, session_id: str, *, producing: bool) -> None:
        """The contact is typing (``producing``) or has stopped. With no window open, nothing.

        Typing holds the window to its ceiling: the quiet has not begun. Stopping starts the wait from now,
        so the message a stop announces still finds the window open. A window being closed is left alone, or
        whoever closes it would run first and the order would be inverted."""
        burst = self._open.get(session_id)
        if burst is None or burst.closing:
            return
        burst.deadline = burst.ceiling if producing else min(self._now() + self._wait, burst.ceiling)
        burst.woke.set()

    def _close(self, burst: PendingBurst) -> None:
        burst.closing = True
        burst.deadline = self._now()
        burst.woke.set()

    async def fire_and_wait(self, session_id: str) -> None:
        """Close the window now and wait until its owner has left it.

        For a message that may not be merged, a tapped button for example, and must not be answered first.
        Moving the deadline would order nothing: the caller could take the conversation's lock before the
        owner woke. The wait is bounded, so an owner that is stuck does not hold the caller."""
        burst = self._open.get(session_id)
        if burst is None:
            return
        self._close(burst)
        try:
            await asyncio.wait_for(burst.closed.wait(), timeout=self._close_wait)
        except asyncio.TimeoutError:
            logger.warning("event=inbound_window_slow_close session_sha=%s",
                           log_sha(session_id, self._digest))

    def fire(self, session_id: str) -> None:
        """Close the window now without waiting: a person of the team answered this conversation. The owner
        learns it from ``out["team_closed"]``."""
        burst = self._open.get(session_id)
        while burst is not None:
            burst.team_closed = True
            self._close(burst)
            burst = burst.before

    def _join(self, burst: PendingBurst, text: str, claims: list,
              notes: "Optional[Mapping[str, Any]]", received_at: "Optional[datetime]") -> None:
        burst.texts.append(text)
        burst.claims.extend(claims)
        burst.keep(notes, received_at)
        if self._full(burst):
            self._close(burst)
        elif not burst.closing:
            now = self._now()
            burst.ceiling = min(now + self._max, burst.hard_ceiling)
            burst.deadline = min(now + self._wait, burst.ceiling)
        burst.woke.set()

    async def collect(self, session_id: str, text: str, *, claims: list, out: "Optional[dict]" = None,
                      adopt_only: bool = False, notes: "Optional[Mapping[str, Any]]" = None,
                      received_at: "Optional[datetime]" = None) -> "Optional[str]":
        """Own the window and return the joined text, or ``None`` when another message owns it.

        ``None`` tells the caller to run no turn: its text is now the owner's, and so are its dedup
        ``claims``, added to the owner's own list so that a turn that fails gives all of them back.

        ``adopt_only`` is a message that may join a window and not open one: with none open it is ``None``,
        and the caller drops it.

        ``notes`` are records of the file this message brought. ``out`` receives ``notes``, the burst's
        (:meth:`PendingBurst.keep`), ``team_closed``, and ``parts``: every text of the burst, in the order they
        came, for whoever has to know which message a word was in. The joined text does not say it, because a
        message may have a line break of its own. With no window (no wait, or a blank ``session_id``) nothing is
        written into ``out``, and the text is one message.

        A blank ``session_id`` is nobody's conversation, so its text is returned as it came: joining two of
        those would put two people in one turn."""
        if not self.enabled:
            return text
        if not session_id:
            return None if adopt_only else text
        burst = self._joinable(session_id)
        if burst is not None:
            self._join(burst, text, claims, notes, received_at)
            return None
        if adopt_only:
            return None
        now = self._now()
        hard = now + self._absolute
        ceiling = min(now + self._max, hard)
        burst = PendingBurst(texts=[text], claims=claims, deadline=min(now + self._wait, ceiling),
                             ceiling=ceiling, woke=asyncio.Event(), closed=asyncio.Event(),
                             hard_ceiling=hard, before=self._open.get(session_id))
        burst.keep(notes, received_at)
        if self._full(burst):
            self._close(burst)
        self._open[session_id] = burst
        waited = False
        try:
            await self._quiet(burst)
            waited = True
        finally:
            if self._open.get(session_id) is burst:
                del self._open[session_id]
            burst.before = None
            burst.closed.set()
            if not waited:
                # The provider was answered long ago and will not deliver this again: say what is lost.
                logger.warning("event=inbound_window_aborted session_sha=%s buffered=%d",
                               log_sha(session_id, self._digest), len(burst.texts))
        if out is not None:
            out["team_closed"] = burst.team_closed
            out["notes"] = burst.notes
            out["parts"] = [t for t in burst.texts if t]
        return "\n".join(t for t in burst.texts if t)

    async def _quiet(self, burst: PendingBurst) -> None:
        """Sleep until the deadline, reading it again every time something moves it."""
        while (remaining := burst.deadline - self._now()) > 0:
            burst.woke.clear()
            # ``asyncio.wait`` and not ``wait_for``: on Python 3.10 a ``wait_for`` whose outer task is
            # cancelled can end in ``TimeoutError``, which here would read as "the wait is over" and run a
            # turn during a shutdown.
            waiter = asyncio.ensure_future(burst.woke.wait())
            try:
                done, _ = await asyncio.wait({waiter}, timeout=remaining)
            finally:
                waiter.cancel()
            if not done:
                return
