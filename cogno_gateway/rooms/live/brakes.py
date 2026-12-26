"""
cogno_gateway.rooms.live.brakes — what a room remembers so that a bot does not speak in it too often.

Seven keys per room, and no more whatever is written in it: that a member of the team wrote, that somebody
asked for silence, that somebody told sad news, that the bot spoke on its own, the interval, and the attempts
of the day and of the hour. None holds a text or a person. Each one is written together with the time it
ends, in one step, so none outlives its span.

**A brake that cannot be read is on.** Every read has a third answer, ``None``, for a store that did not say
(:data:`STORE_DOWN` for a slot), and none of them lets the bot speak.

**A brake that could not be written** (somebody asked for silence while the store was down) is kept by this
process for its whole span, and offered to the store again, for what is left of it, each time this process
reads a brake of any room, until the store answers. **What stays open:** from the request to that read the
other processes do not know it, and one that restarts before it forgets it; neither speaks while the store
is down, so the window is from the moment the store is back to the first line this process considers. And a
mark the store held from before is left as it is, so a request repeated during the failure ends, for the
other processes, when the first one would have.

**Whose it is.** A room is a tenant, a channel and an id, all three required, and every key is spelled by the
host's :class:`~cogno_gateway.rooms.keys.RoomKeys`: one tenant's count is never another's, and the purges of
a room and of a tenant take these keys with the rest. That is why the seven families have to be declared
there (:meth:`LiveFamilies.table`); a :class:`Brakes` over keys that do not know them is refused when it is
built.
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, fields
from typing import Any, Callable, Optional, Protocol, Tuple
from uuid import uuid4

from cogno_gateway.rooms._numbers import finite, whole
from cogno_gateway.rooms.keys import ROOM, KeyFamily, RoomKeyError, RoomKeys, id_text
from cogno_gateway.rooms.live.limits import DAY_S, HOUR_S, LiveLimits

__all__ = [
    "Brakes",
    "InMemoryMarks",
    "LiveFamilies",
    "MarkStore",
    "MarksFull",
    "RedisMarks",
    "SLOT_DAILY_CAP",
    "SLOT_GRANTED",
    "SLOT_HOURLY_CAP",
    "SLOT_INTERVAL",
    "SLOT_REASONS",
    "SPEECH_CLAIMED",
    "SPEECH_REASONS",
    "SPEECH_TAKEN",
    "STORE_DOWN",
    "Where",
]

log = logging.getLogger(__name__)

#: A room: the tenant, the channel and the room's id.
Where = Tuple[str, str, str]

STORE_DOWN = "store_down"
SLOT_GRANTED = "granted"
SLOT_INTERVAL = "interval"
SLOT_DAILY_CAP = "daily_cap"
SLOT_HOURLY_CAP = "hourly_cap"
#: What :meth:`Brakes.take_slot` may answer.
SLOT_REASONS = frozenset({SLOT_GRANTED, SLOT_INTERVAL, SLOT_DAILY_CAP, SLOT_HOURLY_CAP, STORE_DOWN})

SPEECH_CLAIMED = "claimed"
SPEECH_TAKEN = "taken"
#: What :meth:`Brakes.claim_speech` may answer.
SPEECH_REASONS = frozenset({SPEECH_CLAIMED, SPEECH_TAKEN, STORE_DOWN})

#: How many brakes a process keeps for a store that did not take them.
_UNWRITTEN = 1024


# ── where a mark is kept ──────────────────────────────────────────────────────────────────────────
class MarkStore(Protocol):
    """Values that end by themselves. Every write says when, in whole seconds, and each method is ONE step for
    every process that shares the store. A store that cannot answer raises; it never guesses."""

    async def put(self, key: str, value: str, *, ttl_s: int) -> None:
        """Write the value, over what was there."""
        ...

    async def get(self, key: str) -> "Optional[str]":
        """The value, or ``None`` when there is none."""
        ...

    async def take(self, key: str, *, ttl_s: int) -> bool:
        """Write a mark only if there was none. Of two callers at once, only one is told ``True``."""
        ...

    async def count(self, key: str, *, ttl_s: int) -> int:
        """Add one and say how many there are. The first one starts the span; the others do not move it."""
        ...

    async def swap(self, key: str, value: str, *, ttl_s: int) -> "Optional[str]":
        """Write the value and say what was there before it."""
        ...


class MarksFull(RuntimeError):
    """An :class:`InMemoryMarks` with no place for one more key."""


class _NoStore(RuntimeError):
    """The host wired no store: the brakes read as those of one that is down."""


class InMemoryMarks:
    """The marks of ONE process, for development and tests.

    ``max_keys`` is the most it holds. When it is full of live marks a new one is refused with
    :class:`MarksFull` and none is thrown out: forgetting a count would let a room be spoken in again."""

    def __init__(self, *, max_keys: int, clock: "Callable[[], float]" = time.time) -> None:
        self._max = whole(max_keys, "max_keys")
        self._clock = clock
        self._kept: "dict[str, tuple[float, str]]" = {}
        #: No mark ends before this, so a full store looks for ended ones only when there may be some.
        self._next_end = float("inf")

    def __len__(self) -> int:
        return len(self._kept)

    def _now(self) -> float:
        now = finite(self._clock())
        if now is None:
            raise ValueError("the clock must give a finite number")
        return now

    def _live(self, key: str, now: float) -> "Optional[tuple[float, str]]":
        kept = self._kept.get(key)
        if kept is not None and now >= kept[0]:
            del self._kept[key]
            return None
        return kept

    def _write(self, key: str, value: str, ends: float, now: float) -> None:
        if key not in self._kept and len(self._kept) >= self._max:
            if now < self._next_end:
                raise MarksFull("no place for one more mark")
            self._kept = {k: kept for k, kept in self._kept.items() if now < kept[0]}
            self._next_end = min((end for end, _value in self._kept.values()), default=float("inf"))
            if len(self._kept) >= self._max:
                raise MarksFull("no place for one more mark")
        self._kept[key] = (ends, value)
        self._next_end = min(self._next_end, ends)

    async def put(self, key: str, value: str, *, ttl_s: int) -> None:
        now = self._now()
        self._write(key, value, now + whole(ttl_s, "ttl_s"), now)

    async def get(self, key: str) -> "Optional[str]":
        kept = self._live(key, self._now())
        return None if kept is None else kept[1]

    async def take(self, key: str, *, ttl_s: int) -> bool:
        now = self._now()
        if self._live(key, now) is not None:
            return False
        self._write(key, "1", now + whole(ttl_s, "ttl_s"), now)
        return True

    async def count(self, key: str, *, ttl_s: int) -> int:
        now = self._now()
        ends, so_far = self._live(key, now) or (now + whole(ttl_s, "ttl_s"), "0")
        self._write(key, str(int(so_far) + 1), ends, now)
        return int(so_far) + 1

    async def swap(self, key: str, value: str, *, ttl_s: int) -> "Optional[str]":
        now = self._now()
        before = self._live(key, now)
        self._write(key, value, now + whole(ttl_s, "ttl_s"), now)
        return None if before is None else before[1]


class _Unwritten(InMemoryMarks):
    """The brakes a store did not take, each with whether it still has to be offered to it."""

    _OFFERED = "offered"

    def owed(self, now: float) -> "list[tuple[str, float]]":
        """The ones to offer, and when each ends."""
        return [(key, ends) for key, (ends, value) in self._kept.items()
                if now < ends and value != self._OFFERED]

    def offered(self, key: str, ends: float) -> None:
        """The store answered for this one. One written again meanwhile, which ends later, is still owed."""
        if key in self._kept and self._kept[key][0] == ends:
            self._kept[key] = (ends, self._OFFERED)


class RedisMarks:
    """The marks over Redis 6.2 or later, for every process of a deployment. ``redis`` is an asyncio client
    with ``pipeline(transaction=True)``, whatever it decodes."""

    def __init__(self, redis: Any) -> None:
        self._redis = redis

    async def put(self, key: str, value: str, *, ttl_s: int) -> None:
        if not _done(await self._redis.set(key, value, ex=ttl_s)):
            raise ValueError("the store did not say that it wrote")

    async def get(self, key: str) -> "Optional[str]":
        return _as_text(await self._redis.get(key))

    async def take(self, key: str, *, ttl_s: int) -> bool:
        said = await self._redis.set(key, "1", nx=True, ex=ttl_s)
        if said is None or said is False:
            return False
        if not _done(said):
            raise ValueError("the store did not say whether it wrote")
        return True

    async def count(self, key: str, *, ttl_s: int) -> int:
        """Two commands in one transaction, so that a count never exists without its end."""
        both = self._redis.pipeline(transaction=True)
        both.set(key, 0, nx=True, ex=ttl_s)
        both.incr(key)
        return whole((await both.execute())[-1], "the count")

    async def swap(self, key: str, value: str, *, ttl_s: int) -> "Optional[str]":
        return _as_text(await self._redis.set(key, value, ex=ttl_s, get=True))


def _done(said: Any) -> bool:
    return said is True or said in ("OK", b"OK")


def _as_text(raw: Any) -> "Optional[str]":
    """What a client gave for a value: text, bytes or nothing. Anything else is no answer."""
    if raw is None or isinstance(raw, str):
        return raw
    if isinstance(raw, bytes):
        return raw.decode("utf-8", "replace")
    raise ValueError("the store did not answer with a value")


# ── the seven families ────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class LiveFamilies:
    """The key prefix of each thing a room remembers. All seven are the host's, so that a store that already
    holds them goes on being read; :meth:`under` names them for a store that does not."""

    team: str
    hush: str
    sad: str
    spoke: str
    interval: str
    day: str
    hour: str

    @classmethod
    def under(cls, room_prefix: str) -> "LiveFamilies":
        """Seven names beside the buffer's own ``room_prefix``."""
        return cls(**{f.name: f"{room_prefix}_live_{f.name}" for f in fields(cls)})

    def table(self) -> "tuple[KeyFamily, ...]":
        """What to declare in :class:`~cogno_gateway.rooms.keys.RoomKeys`, for the purges to reach them."""
        return tuple(KeyFamily(getattr(self, f.name), ROOM) for f in fields(self))


# ── the brakes ────────────────────────────────────────────────────────────────────────────────────
class Brakes:
    """The brakes of every room of a deployment. ``marks`` is where they are kept, and ``None``, a host with
    no store, reads as one that is down. ``clock`` measures only what the store did not take.

    Nothing here raises, but :meth:`name_line` when it is given no id. ``where`` is always
    ``(tenant, channel, room)``, and an id of it that is missing is a brake that cannot be read."""

    def __init__(self, marks: "Optional[MarkStore]", *, keys: RoomKeys, families: LiveFamilies,
                 limits: LiveLimits, clock: "Callable[[], float]" = time.time) -> None:
        if not set(families.table()) <= set(keys.foreign_families):
            raise ValueError("the families of the brakes must be declared in the room's keys")
        self._marks, self._keys, self._families = marks, keys, families
        self._limits, self._clock = limits, clock
        self._unwritten = _Unwritten(max_keys=_UNWRITTEN, clock=clock)
        #: Is there any of them to offer to the store? It saves looking at each one at every read.
        self._owes = False
        #: Until when every room is quiet, because a brake was lost and nobody can say whose.
        self._all_quiet_until = float("-inf")

    @property
    def limits(self) -> LiveLimits:
        return self._limits

    def _store(self) -> MarkStore:
        if self._marks is None:
            raise _NoStore
        return self._marks

    def _key(self, prefix: str, where: Where) -> str:
        tenant_id, channel, room = where
        return self._keys.family_key(prefix, tenant_id, channel, room)

    def _now(self) -> "Optional[float]":
        try:
            return finite(self._clock())
        except Exception:  # noqa: BLE001 — a clock that raises tells no time
            return None

    @staticmethod
    def _failed(op: str, error: str) -> None:
        log.warning("event=group_engage_store_failed op=%s error=%s", op, error)

    # ── what keeps a room quiet ──────────────────────────────────────────────────────────────────
    async def _quiet_for(self, op: str, prefix: str, where: Where, ttl_s: int) -> bool:
        try:
            key = self._key(prefix, where)
        except ValueError as exc:                  # a room with no name: its brakes read as on for ever
            self._failed(op, type(exc).__name__)
            return False
        try:
            await self._store().put(key, "1", ttl_s=ttl_s)
            return True
        except Exception as exc:  # noqa: BLE001 — a brake that was not written is kept here
            self._failed(op, type(exc).__name__)
        try:
            await self._unwritten.put(key, "1", ttl_s=ttl_s)
            self._owes = True
        except Exception:  # noqa: BLE001 — one brake was lost: until it would have ended, nobody speaks
            now = self._now()
            self._all_quiet_until = max(self._all_quiet_until, float("inf") if now is None else now + ttl_s)
        return False

    async def _is_on(self, op: str, prefix: str, where: Where) -> "Optional[bool]":
        kept = False
        try:
            key = self._key(prefix, where)
            now = self._now()
            if now is None:
                return None
            kept = await self._unwritten.get(key) is not None
            await self._offer_again(now)
            if now < self._all_quiet_until:
                return None
            return kept or await self._store().get(key) is not None
        except Exception as exc:  # noqa: BLE001 — «not known» is an answer, and not «no»
            self._failed(op, type(exc).__name__)
            return True if kept else None

    async def _offer_again(self, now: float) -> None:
        """Offer the store what it did not take, each for what is left of its span, for the other processes to
        know it. Only where it holds nothing: what it holds may have been asked for later than this. The first
        one that fails ends the round, and the rest waits for the next."""
        if not self._owes:
            return
        self._owes = finished = False
        try:
            for key, ends in self._unwritten.owed(now):
                await self._store().take(key, ttl_s=math.ceil(ends - now))
                self._unwritten.offered(key, ends)
            finished = True
        finally:                                    # a round that failed, or was cancelled, is still owed
            self._owes = self._owes or not finished

    async def note_team(self, where: Where) -> bool:
        """Somebody of the team wrote here: quiet for ``team_quiet_s``. ``False`` when only this process knows
        it so far, here as in :meth:`note_hush` and :meth:`note_sad`."""
        return await self._quiet_for("note_team", self._families.team, where, self._limits.team_quiet_s)

    async def note_hush(self, where: Where) -> bool:
        """A member asked for silence: quiet for ``hush_s`` from NOW. Asked again, the span starts again; it
        never adds up."""
        return await self._quiet_for("note_hush", self._families.hush, where, self._limits.hush_s)

    async def note_sad(self, where: Where) -> bool:
        """A member told sad news: quiet for ``sad_s`` from NOW, however many lines follow it."""
        return await self._quiet_for("note_sad", self._families.sad, where, self._limits.sad_s)

    async def team_active(self, where: Where) -> "Optional[bool]":
        """Is the team writing here? ``None`` is «not known», here as in :meth:`hushed` and :meth:`sad`."""
        return await self._is_on("team_active", self._families.team, where)

    async def hushed(self, where: Where) -> "Optional[bool]":
        """Was silence asked for here?"""
        return await self._is_on("hushed", self._families.hush, where)

    async def sad(self, where: Where) -> "Optional[bool]":
        """Was sad news told here?"""
        return await self._is_on("sad", self._families.sad, where)

    # ── what the bot said on its own ─────────────────────────────────────────────────────────────
    async def spoke(self, where: Where) -> "Optional[str]":
        """The room's spoke mark: the id of the line the bot last said on its own, a value that is no line's
        while nobody named it (:meth:`name_line`), ``""`` when it has not spoken for ``spoke_s``, and ``None``
        when nobody can tell."""
        try:
            return await self._store().get(self._key(self._families.spoke, where)) or ""
        except Exception as exc:  # noqa: BLE001 — cannot tell whether it spoke
            self._failed("spoke", type(exc).__name__)
            return None

    async def claim_speech(self, where: Where, *, before: str) -> str:
        """Take the word in this room, BEFORE the send: one of :data:`SPEECH_REASONS`.

        ``before`` is what :meth:`spoke` said when the turn began. The mark is written and what it replaced is
        read in one step, so of two turns that thought at the same time only one is told
        :data:`SPEECH_CLAIMED`. A mark that cannot be written lets nothing out: what nobody remembers would be
        said again. It stays when the channel refuses the send, which may have been delivered all the same."""
        try:
            key = self._key(self._families.spoke, where)
            was = await self._store().swap(key, f"pending-{uuid4().hex}", ttl_s=self._limits.spoke_s)
        except Exception as exc:  # noqa: BLE001 — cannot remember it, so it is not said
            self._failed("claim_speech", type(exc).__name__)
            return STORE_DOWN
        return SPEECH_CLAIMED if not was or was == before else SPEECH_TAKEN

    async def name_line(self, where: Where, line_id: str) -> bool:
        """Say WHICH line went out, which is what an answer to it is recognised by. When this write fails the
        claim stands, and nothing is continued. An id that is blank or none names no line, and would erase the
        claim: it is refused with :class:`~cogno_gateway.rooms.keys.RoomKeyError`, and nothing is written."""
        named = id_text(line_id)
        if not named.strip():
            raise RoomKeyError("the id of the line is missing")
        try:
            await self._store().put(self._key(self._families.spoke, where), named,
                                    ttl_s=self._limits.spoke_s)
            return True
        except Exception as exc:  # noqa: BLE001 — the claim is still there
            self._failed("name_line", type(exc).__name__)
            return False

    # ── how often ────────────────────────────────────────────────────────────────────────────────
    async def take_slot(self, where: Where, *, follow_up: bool) -> "tuple[str, int]":
        """One more attempt: ``(reason, attempt)``, the first of :data:`SLOT_REASONS`, the second the number
        this attempt has in the day (0 when it was not counted). Only :data:`SLOT_GRANTED` may go on.

        The interval comes first and counts nothing when it says no, so a burst of lines does not eat the
        day. ``follow_up=True``, the literal, is the turn that goes on with the bot's own question: it does
        not wait for the interval. Then the day, and then the hour, which count every turn there is."""
        limits = self._limits
        try:
            store = self._store()
            if follow_up is not True and not await store.take(
                    self._key(self._families.interval, where), ttl_s=limits.interval_s):
                return SLOT_INTERVAL, 0
            attempt = await store.count(self._key(self._families.day, where), ttl_s=DAY_S)
            if attempt > limits.daily_cap:
                return SLOT_DAILY_CAP, attempt
            if await store.count(self._key(self._families.hour, where), ttl_s=HOUR_S) > limits.hourly_cap:
                return SLOT_HOURLY_CAP, attempt
            return SLOT_GRANTED, attempt
        except Exception as exc:  # noqa: BLE001 — a count nobody could make is a cap that was reached
            self._failed("take_slot", type(exc).__name__)
            return STORE_DOWN, 0
