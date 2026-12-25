"""
cogno_gateway.rooms.buffer — the room's recent messages: short, ephemeral, read only on a call.

* **What it holds.** The last ``RoomLimits.lines`` messages of a room with who wrote them, as the host
  appends them: a host that resolves the author first and appends afterwards keeps the lines of people
  it knows and of nobody else. The bot's own line is written by one function,
  :func:`~cogno_gateway.rooms.helpers.record_bot_send`.
* **How long.** ``RoomLimits.lines_ttl_s`` of silence; a room that keeps talking keeps its last lines.
  Receiving is not keeping: the long store a room may opt into is
  :mod:`cogno_gateway.rooms.history`, and it is a different object.
* **Exactly once per message.** A message is appended under its provider id with an atomic claim, so a
  redelivery adds nothing. A long reply sent in several chunks is ONE line that carries every chunk's
  id in ``bot_ids``, and claims them all. A claim holds no text and lives ``RoomLimits.lines_ttl_s`` from
  the FIRST delivery, whatever is purged meanwhile: it is what keeps a redelivery of an erased message from
  bringing it back. Later than that, a redelivery is a new message, so that span is no shorter than the
  time your provider keeps redelivering.
* **The bot's own sent ids, apart from the lines.** «Is this quoted message one of mine?» is asked long
  after the line left the context, so every bot line also leaves its ids in a memory that holds ONLY
  ids, each for ``RoomLimits.bot_ids_ttl_s`` from its own send. Only a line the host marked
  ``from_bot`` writes it: a member who forges an id never passes as the bot.
* **The off-topic counter, the pause and the one-shot slots**, per member of a room (and, for the first
  two, per contact of a private chat): the member is part of the key, so the purge of a person takes
  them.

**Purges.** ``purge_author``, ``purge_room`` and ``purge_tenant`` walk the table of
:class:`~cogno_gateway.rooms.keys.RoomKeys`, one key at a time, and delete a key only after its exact
check. Each returns how many LINES went; the other keys go without being counted. A failure is raised,
never reported as a smaller number: a purge that stops half way is run again.

Two implementations of one contract, :class:`RoomBuffer`: :class:`InMemoryRoomBuffer` for development and
tests, :class:`RedisRoomBuffer` over an asyncio Redis client the host hands in. Nothing here opens a
connection, reads the environment or writes a log line.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass, fields, replace
from typing import (
    Any,
    AsyncIterator,
    Callable,
    Mapping,
    MutableMapping,
    Optional,
    Protocol,
    runtime_checkable,
)

from cogno_gateway.rooms._numbers import finite, whole
from cogno_gateway.rooms.keys import KeyScan, RoomKeys, id_text

__all__ = [
    "BOT_ID_PREFIX",
    "InMemoryRoomBuffer",
    "MEDIA_PLACEHOLDERS",
    "RedisRoomBuffer",
    "RoomBuffer",
    "RoomLimits",
    "RoomLine",
    "bot_message_id",
    "line_text",
]

#: How the bot's line carries a provider id. A member's line keeps the raw id.
BOT_ID_PREFIX = "bot:"

#: What stands for a media with no caption, by :class:`~cogno_gateway.types.MessageKind` value. A
#: neutral default: a host whose rooms speak another language passes its own to :func:`line_text`.
MEDIA_PLACEHOLDERS: "Mapping[str, str]" = {
    "audio": "[audio]", "image": "[image]", "video": "[video]", "document": "[document]",
    "sticker": "[sticker]"}


@dataclass(frozen=True)
class RoomLimits:
    """Every ceiling of a room, in one place and all of them the host's. Each is a whole number of at
    least 1; anything else is refused, so a limit can never read as «none».

    * ``lines`` / ``lines_ttl_s`` — how many lines a room keeps and for how long a silent one keeps them;
    * ``line_chars`` — where a line is cut: it is context, never a document;
    * ``bot_ids`` / ``bot_ids_ttl_s`` — how many of the bot's own message ids a room remembers and for
      how long each, from its own send;
    * ``offtopic_hits`` / ``offtopic_window_s`` / ``mute_ttl_s`` — how many off-topic turns inside the
      window pause somebody, and for how long;
    * ``slot_chars`` — the longest one-shot value; a longer one is refused, never cut."""

    lines: int
    lines_ttl_s: int
    line_chars: int
    bot_ids: int
    bot_ids_ttl_s: int
    offtopic_hits: int
    offtopic_window_s: int
    mute_ttl_s: int
    slot_chars: int

    def __post_init__(self) -> None:
        for f in fields(self):
            whole(getattr(self, f.name), f.name)


@dataclass(frozen=True, repr=False)
class RoomLine:
    """One message of the room: who wrote it (the host's id and label of a known person, or the bot),
    what (the text or the caption), when, and the provider id that makes it appended once.

    * ``answered`` — on a BOT line, the person it answered. The answer may quote them, so it leaves the
      buffer WITH them. ``""`` on a member's line.
    * ``bot_ids`` — on a BOT line, every id of a reply that was sent in chunks (``message_id`` is the
      first): a reply to ANY chunk is a reply to the bot.
    * ``in_reply_to`` — on a BOT line, the provider id of the message it replied to. Only the long store
      reads it.

    Its ``repr`` has no text, no name and no id."""

    message_id: str
    author_id: str
    author_label: str
    text: str
    ts: float
    from_bot: bool = False
    answered: str = ""
    bot_ids: "tuple[str, ...]" = ()
    in_reply_to: str = ""

    def __repr__(self) -> str:
        return f"RoomLine(from_bot={self.from_bot is True}, chars={len(str(self.text))})"


def bot_message_id(provider_id: str) -> str:
    """A provider id as the bot's own line carries it."""
    return f"{BOT_ID_PREFIX}{provider_id}"


def line_text(msg: Any, *, mask: "Optional[Callable[[str], str]]", max_chars: "Optional[int]",
              placeholders: "Mapping[str, str]" = MEDIA_PLACEHOLDERS) -> str:
    """The text of a room line: the message's text or caption; a media with no caption becomes its
    placeholder (nothing is transcribed for a line that did not call the bot).

    ``mask`` removes what must never stay in a room's memory (a secret somebody types to confirm
    something) BEFORE the cut. It has no default: a host with nothing to remove says ``None``.

    ``max_chars`` is where the text is cut. ``None`` leaves it whole, which is right for a line on its way
    to a buffer: the buffer cuts it at its own ceiling, and a long store that masks personal data reads it
    before a number is cut in half."""
    text = str(getattr(msg, "text", "") or "").strip()
    if not text:
        kind = str(getattr(getattr(msg, "kind", None), "value", getattr(msg, "kind", "")) or "")
        text = placeholders.get(kind.lower(), "")
    if mask is not None:
        text = mask(text)
    return text if max_chars is None else text[:whole(max_chars, "max_chars")]


@runtime_checkable
class RoomBuffer(Protocol):
    """The buffer's contract. ``tenant_id`` and ``room`` are required everywhere, and one that is blank is
    refused (:class:`~cogno_gateway.rooms.keys.RoomKeyError`). An id given as a whole number is its text, in
    a line as in an argument (:func:`~cogno_gateway.rooms.keys.id_text`)."""

    async def append(self, tenant_id: str, channel: str, room: str, line: RoomLine) -> bool:
        """Keep one line, its text cut at the buffer's own ceiling. ``False`` when its id was already
        there."""
        ...

    async def claim(self, tenant_id: str, channel: str, room: str, message_id: str) -> bool:
        """Take the once-only claim of a message and keep NO line: for one the room's context does not hear
        and the host still stores somewhere else. ``False`` when that message was already here, by either
        door, and also after its line was purged."""
        ...

    async def recent(self, tenant_id: str, channel: str, room: str, *,
                     limit: "Optional[int]" = None) -> "list[RoomLine]":
        """The newest ``limit`` lines, oldest first (``None``: as many as the room keeps)."""
        ...

    async def is_bot_message(self, tenant_id: str, channel: str, room: str, stanza_id: str) -> bool:
        """Is this raw provider id one the BOT sent into this room? Asked of the id memory, never of the
        lines."""
        ...

    async def bot_sent_within(self, tenant_id: str, channel: str, room: str, seconds: float) -> bool:
        """Did the bot send anything into this room in the last ``seconds``?"""
        ...

    async def purge_author(self, tenant_id: str, author_id: str) -> int:
        """One person out of every room of the tenant: their lines, the bot's answers to them (with those
        answers' ids), and every key that is about them."""
        ...

    async def purge_room(self, tenant_id: str, room: str) -> int:
        """One room, on every channel, in every family that has a room. The claims stay."""
        ...

    async def purge_tenant(self, tenant_id: str) -> int:
        """Every key of the tenant, in every family: for a tenant that leaves. Its claims go too, so what
        its provider still redelivers would be new again."""
        ...

    async def note_offtopic(self, tenant_id: str, channel: str, room: str, author_id: str) -> int:
        """Record one off-topic turn and return how many are in the window; the one that reaches the
        limit pauses the member and starts the count again."""
        ...

    async def is_muted(self, tenant_id: str, channel: str, room: str, author_id: str) -> bool:
        """Is this member paused in this room?"""
        ...

    async def note_dm_offtopic(self, tenant_id: str, channel: str, user_id: str) -> int:
        """:meth:`note_offtopic` for a private chat, which has no room."""
        ...

    async def is_dm_muted(self, tenant_id: str, channel: str, user_id: str) -> bool:
        """:meth:`is_muted` for a private chat."""
        ...

    async def put_slot(self, slot: str, tenant_id: str, channel: str, room: str, author_id: str,
                       value: str, *, ttl_s: int) -> None:
        """Keep one opaque value for this member under a declared ``slot``, for ``ttl_s``; it replaces the
        one that was there. A value over ``RoomLimits.slot_chars`` is refused with its length and
        nothing else."""
        ...

    async def take_slot(self, slot: str, tenant_id: str, channel: str, room: str,
                        author_id: str) -> "Optional[str]":
        """Read AND remove it, in one step: of two callers at once, only one gets the value."""
        ...


def _seconds(value: Any) -> float:
    span = finite(value)
    if span is None or span < 0:
        raise ValueError("seconds must be a finite number, not negative")
    return span


def _slot_value(value: Any, limits: RoomLimits) -> str:
    if not isinstance(value, str):
        raise ValueError("a slot keeps text")
    if len(value) > limits.slot_chars:
        raise ValueError(f"the slot's value is too long: {len(value)} > {limits.slot_chars}")
    return value


def _as_text(raw: Any) -> "Optional[str]":
    """A Redis reply as ``str``, whatever the client decodes; ``None`` kept."""
    if raw is None:
        return None
    return raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw)


def _of_author(line: RoomLine, author_id: str) -> bool:
    """A line that goes with ``author_id``: theirs, or the bot's answer to them."""
    return bool(author_id) and (line.author_id == author_id or line.answered == author_id)


def _line_ids(line: RoomLine) -> "list[str]":
    """Every id this line claims: ``message_id`` first, then its sibling chunks, each once."""
    ids = [line.message_id]
    for bid in line.bot_ids:
        if bid and bid not in ids:
            ids.append(bid)
    return ids


def _bounded(line: RoomLine, limits: RoomLimits) -> RoomLine:
    """The line as it is stored: its text within the ceiling, a time that is a number (one that is not would
    never grow old), and every id as text, which is what a purge looks for."""
    if finite(line.ts) is None:
        raise ValueError("a line's time must be a finite number")
    return replace(line, message_id=id_text(line.message_id), author_id=id_text(line.author_id),
                   answered=id_text(line.answered), in_reply_to=id_text(line.in_reply_to),
                   bot_ids=tuple(id_text(i) for i in line.bot_ids or ()), text=line.text[:limits.line_chars])


class InMemoryRoomBuffer:
    """The buffer inside one process, for development and tests: the contract of
    :class:`RedisRoomBuffer` over the same keys and the same checks. ``families`` the host writes
    elsewhere are not in this process's memory, so a purge here has nothing of theirs to take."""

    def __init__(self, *, keys: RoomKeys, limits: RoomLimits,
                 clock: "Callable[[], float]" = time.time) -> None:
        self._keys = keys
        self._limits = limits
        self._clock = clock
        self._rooms: "dict[str, tuple[float, list[RoomLine]]]" = {}
        self._claims: "dict[tuple[str, str], float]" = {}
        #: room key → {id: when it was sent}, OLDEST first (an id written again moves to the end).
        self._bot_ids: "dict[str, dict[str, float]]" = {}
        #: counter key → the hits still in the window; pause key → when it ends; slot key → (end, value).
        self._offtopic: "dict[str, list[float]]" = {}
        self._mutes: "dict[str, float]" = {}
        self._slots: "dict[str, tuple[float, str]]" = {}

    def _expire(self, now: float) -> None:
        limits = self._limits
        for room in [k for k, (at, _l) in self._rooms.items() if now - at >= limits.lines_ttl_s]:
            del self._rooms[room]
        for claim in [k for k, at in self._claims.items() if now - at >= limits.lines_ttl_s]:
            del self._claims[claim]
        for room in list(self._bot_ids):
            ids = self._bot_ids[room]
            while ids and now - next(iter(ids.values())) >= limits.bot_ids_ttl_s:
                del ids[next(iter(ids))]            # oldest first: stop at the first live one
            if not ids:
                del self._bot_ids[room]
        for key in [k for k, hits in self._offtopic.items()
                    if now - hits[-1] >= limits.offtopic_window_s]:
            del self._offtopic[key]
        for key in [k for k, ends in self._mutes.items() if now >= ends]:
            del self._mutes[key]
        for key in [k for k, (ends, _v) in self._slots.items() if now >= ends]:
            del self._slots[key]

    def _now(self) -> float:
        now = self._clock()
        self._expire(now)
        return now

    def _remember(self, key: str, ids: "list[str]", now: float) -> None:
        mine = self._bot_ids.setdefault(key, {})
        for i in ids:
            mine.pop(i, None)
            mine[i] = now
        while len(mine) > self._limits.bot_ids:
            del mine[next(iter(mine))]              # the ceiling drops the OLDEST

    def _take(self, key: str, ids: "list[str]", now: float) -> bool:
        if any((key, i) in self._claims for i in ids):
            return False
        for i in ids:
            self._claims[(key, i)] = now
        return True

    async def claim(self, tenant_id: str, channel: str, room: str, message_id: str) -> bool:
        return self._take(self._keys.lines(tenant_id, channel, room), [id_text(message_id)], self._now())

    async def append(self, tenant_id: str, channel: str, room: str, line: RoomLine) -> bool:
        line = _bounded(line, self._limits)
        now = self._now()
        key = self._keys.lines(tenant_id, channel, room)
        # The line is kept by the call that finds EVERY one of its ids free, and then holds them all.
        ids = _line_ids(line)
        if not self._take(key, ids, now):
            return False
        _at, lines = self._rooms.get(key, (now, []))
        self._rooms[key] = (now, (lines + [line])[-self._limits.lines:])
        if line.from_bot is True:
            self._remember(self._keys.bot_ids(tenant_id, channel, room), ids, now)
        return True

    async def recent(self, tenant_id: str, channel: str, room: str, *,
                     limit: "Optional[int]" = None) -> "list[RoomLine]":
        key = self._keys.lines(tenant_id, channel, room)
        self._now()
        _at, lines = self._rooms.get(key, (0.0, []))
        wanted = self._limits.lines if limit is None else limit
        return list(lines[-wanted:]) if wanted > 0 else []

    async def is_bot_message(self, tenant_id: str, channel: str, room: str, stanza_id: str) -> bool:
        key = self._keys.bot_ids(tenant_id, channel, room)
        if not stanza_id:
            return False
        self._now()
        return bot_message_id(stanza_id) in self._bot_ids.get(key, {})

    async def bot_sent_within(self, tenant_id: str, channel: str, room: str, seconds: float) -> bool:
        span = _seconds(seconds)
        key = self._keys.bot_ids(tenant_id, channel, room)
        now = self._now()
        mine = self._bot_ids.get(key, {})
        return bool(mine) and now - max(mine.values()) < span

    def _note(self, counter: str, mute: str) -> int:
        now = self._now()
        hits = [t for t in self._offtopic.get(counter, [])
                if now - t < self._limits.offtopic_window_s]
        hits.append(now)
        if len(hits) >= self._limits.offtopic_hits:
            self._mutes[mute] = now + self._limits.mute_ttl_s
            self._offtopic.pop(counter, None)
        else:
            self._offtopic[counter] = hits
        return len(hits)

    def _is_paused(self, mute: str) -> bool:
        self._now()
        return mute in self._mutes

    async def note_offtopic(self, tenant_id: str, channel: str, room: str, author_id: str) -> int:
        return self._note(self._keys.offtopic(tenant_id, channel, room, author_id),
                          self._keys.mute(tenant_id, channel, room, author_id))

    async def is_muted(self, tenant_id: str, channel: str, room: str, author_id: str) -> bool:
        return self._is_paused(self._keys.mute(tenant_id, channel, room, author_id))

    async def note_dm_offtopic(self, tenant_id: str, channel: str, user_id: str) -> int:
        return self._note(self._keys.dm_offtopic(tenant_id, channel, user_id),
                          self._keys.dm_mute(tenant_id, channel, user_id))

    async def is_dm_muted(self, tenant_id: str, channel: str, user_id: str) -> bool:
        return self._is_paused(self._keys.dm_mute(tenant_id, channel, user_id))

    async def put_slot(self, slot: str, tenant_id: str, channel: str, room: str, author_id: str,
                       value: str, *, ttl_s: int) -> None:
        key = self._keys.slot(slot, tenant_id, channel, room, author_id)
        kept = _slot_value(value, self._limits)
        self._slots[key] = (self._now() + whole(ttl_s, "ttl_s"), kept)

    async def take_slot(self, slot: str, tenant_id: str, channel: str, room: str,
                        author_id: str) -> "Optional[str]":
        key = self._keys.slot(slot, tenant_id, channel, room, author_id)
        self._now()
        entry = self._slots.pop(key, None)
        return None if entry is None else entry[1]

    def _stores(self) -> "tuple[MutableMapping[str, Any], ...]":
        return (self._bot_ids, self._offtopic, self._mutes, self._slots)

    def _drop(self, scans: "list[KeyScan]") -> int:
        """Delete every key one of ``scans`` owns; how many LINES went. An expired line is already gone."""
        self._now()
        gone = 0
        for scan in scans:
            for key in [k for k in self._rooms if scan.owns(k)]:
                gone += len(self._rooms.pop(key)[1])
            for store in self._stores():
                for key in [k for k in store if scan.owns(k)]:
                    del store[key]
        return gone

    async def purge_author(self, tenant_id: str, author_id: str) -> int:
        scans = self._keys.person_scans(tenant_id, author_id)
        author_id = id_text(author_id)
        self._now()
        gone = 0
        for key in [k for k in self._rooms if self._keys.is_lines_key(tenant_id, k)]:
            at, lines = self._rooms[key]
            kept = [ln for ln in lines if not _of_author(ln, author_id)]
            gone += len(lines) - len(kept)
            self._rooms[key] = (at, kept)          # the room keeps its clock: the TTL is unmoved
            mine = self._bot_ids.get(self._keys.bot_ids_beside(key), {})
            for ln in lines:
                if ln.from_bot is True and _of_author(ln, author_id):
                    for i in _line_ids(ln):         # the answer leaves WITH its ids
                        mine.pop(i, None)
        self._drop(scans)
        return gone

    async def purge_room(self, tenant_id: str, room: str) -> int:
        return self._drop(self._keys.room_scans(tenant_id, room))

    async def purge_tenant(self, tenant_id: str) -> int:
        scans = self._keys.tenant_scans(tenant_id)
        for claim in [c for c in self._claims if scans[0].owns(c[0])]:
            del self._claims[claim]
        return self._drop(scans)


class RedisRoomBuffer:
    """The buffer over Redis, shared by every process. ``client`` is an asyncio Redis client of the host's
    (``redis.asyncio`` or anything with the same methods, ``pipeline(transaction=True)`` among them);
    Redis 6.2 or later, for ``GETDEL``.

    Per room, a LIST of JSON lines (``RPUSH`` and ``LTRIM``) and, per message, a claim taken with
    ``SET NX EX`` BEFORE the push: only the call that took it pushes. The list's TTL is renewed by every
    append. The bot's ids are a SORTED SET scored by when each was sent, so each lives its own time
    whatever the room does afterwards; the off-topic counter is another, scored by the hit.

    **No key is ever without a TTL.** A key written by one command takes its TTL in that command; one that
    needs several is written by :meth:`_store`, in one ``MULTI`` that also carries its ``EXPIRE``. A process
    that dies half way through an append leaves the claim, which has its own TTL, and no line: that one
    message is missing from the room's context, and nobody's text outlives its time."""

    def __init__(self, client: Any, *, keys: RoomKeys, limits: RoomLimits,
                 clock: "Callable[[], float]" = time.time) -> None:
        self._r = client
        self._keys = keys
        self._limits = limits
        self._clock = clock                     # scores the ids and the hits; every TTL is Redis's own

    async def _store(self, *writes: "tuple[str, int, list[tuple[Any, ...]]]") -> "list[Any]":
        """The ONE writer of a key that takes more than one command. Each of ``writes`` is a key, its TTL in
        seconds and the commands that write it (the client's method, then what follows the key).

        Everything goes in one ``MULTI``, every key's ``EXPIRE`` with it: the server applies all of it or
        none, so no failure leaves a key without a TTL. A TTL that is not a whole number of at least 1 is
        refused before anything is sent. Returns the replies, in order, the ``EXPIRE``s' among them."""
        for _key, ttl_s, _commands in writes:
            whole(ttl_s, "ttl_s")
        pipe = self._r.pipeline(transaction=True)
        for key, ttl_s, commands in writes:
            for name, *args in commands:
                getattr(pipe, name)(key, *args)
            pipe.expire(key, ttl_s)
        return list(await pipe.execute())

    async def claim(self, tenant_id: str, channel: str, room: str, message_id: str) -> bool:
        return bool(await self._r.set(self._keys.claim(tenant_id, channel, room, message_id), "1", nx=True,
                                      ex=self._limits.lines_ttl_s))

    async def append(self, tenant_id: str, channel: str, room: str, line: RoomLine) -> bool:
        line = _bounded(line, self._limits)
        payload = json.dumps(asdict(line), ensure_ascii=False)
        limits = self._limits
        key = self._keys.lines(tenant_id, channel, room)
        # The FIRST id gates the push; the sibling chunks are claimed too, so a redelivery of any chunk
        # adds nothing.
        ids = _line_ids(line)
        if not await self.claim(tenant_id, channel, room, ids[0]):
            return False
        for bid in ids[1:]:
            await self.claim(tenant_id, channel, room, bid)
        writes: "list[tuple[str, int, list[tuple[Any, ...]]]]" = [
            (key, limits.lines_ttl_s, [("rpush", payload), ("ltrim", -limits.lines, -1)])]
        if line.from_bot is True:
            now = float(self._clock())
            writes.append((self._keys.bot_ids(tenant_id, channel, room), limits.bot_ids_ttl_s, [
                ("zadd", {i: now for i in ids}),
                ("zremrangebyscore", "-inf", now - limits.bot_ids_ttl_s),
                ("zremrangebyrank", 0, -(limits.bot_ids + 1))]))
        await self._store(*writes)
        return True

    async def recent(self, tenant_id: str, channel: str, room: str, *,
                     limit: "Optional[int]" = None) -> "list[RoomLine]":
        key = self._keys.lines(tenant_id, channel, room)
        wanted = self._limits.lines if limit is None else limit
        if wanted <= 0:
            return []
        out: "list[RoomLine]" = []
        for item in await self._r.lrange(key, -wanted, -1) or ():
            line = self._read(item)
            if line is not None:
                out.append(line)
        return out

    def _read(self, item: Any) -> "Optional[RoomLine]":
        """One stored line, or ``None`` for one that cannot be read: it is skipped, never raised."""
        try:
            d = json.loads(item)
            return RoomLine(message_id=str(d["message_id"]), author_id=str(d.get("author_id", "")),
                            author_label=str(d.get("author_label", "")),
                            text=str(d.get("text", ""))[:self._limits.line_chars],
                            ts=float(d.get("ts", 0.0)), from_bot=d.get("from_bot", False) is True,
                            answered=str(d.get("answered", "")),
                            bot_ids=tuple(str(b) for b in d.get("bot_ids", ()) or ()),
                            in_reply_to=str(d.get("in_reply_to", "")))
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
            return None

    async def is_bot_message(self, tenant_id: str, channel: str, room: str, stanza_id: str) -> bool:
        key = self._keys.bot_ids(tenant_id, channel, room)
        if not stanza_id:
            return False
        at = await self._r.zscore(key, bot_message_id(stanza_id))
        return at is not None and float(self._clock()) - float(at) < self._limits.bot_ids_ttl_s

    async def bot_sent_within(self, tenant_id: str, channel: str, room: str, seconds: float) -> bool:
        key = self._keys.bot_ids(tenant_id, channel, room)
        span = _seconds(seconds)
        return bool(await self._r.zcount(key, f"({float(self._clock()) - span}", "+inf"))

    async def _note(self, counter: str, mute: str) -> int:
        """One hit into a sorted set, the window trimmed, the count read. The member is unique, so two
        hits on the same tick are two hits."""
        limits = self._limits
        now = float(self._clock())
        _added, _trimmed, held, _expires = await self._store((counter, limits.offtopic_window_s, [
            ("zadd", {f"{now}:{os.urandom(6).hex()}": now}),
            ("zremrangebyscore", "-inf", now - limits.offtopic_window_s),
            ("zcard",)]))
        count = int(held or 0)
        if count >= limits.offtopic_hits:
            await self._r.set(mute, "1", ex=limits.mute_ttl_s)
            await self._r.delete(counter)
        return count

    async def note_offtopic(self, tenant_id: str, channel: str, room: str, author_id: str) -> int:
        return await self._note(self._keys.offtopic(tenant_id, channel, room, author_id),
                                self._keys.mute(tenant_id, channel, room, author_id))

    async def is_muted(self, tenant_id: str, channel: str, room: str, author_id: str) -> bool:
        return bool(await self._r.exists(self._keys.mute(tenant_id, channel, room, author_id)))

    async def note_dm_offtopic(self, tenant_id: str, channel: str, user_id: str) -> int:
        return await self._note(self._keys.dm_offtopic(tenant_id, channel, user_id),
                                self._keys.dm_mute(tenant_id, channel, user_id))

    async def is_dm_muted(self, tenant_id: str, channel: str, user_id: str) -> bool:
        return bool(await self._r.exists(self._keys.dm_mute(tenant_id, channel, user_id)))

    async def put_slot(self, slot: str, tenant_id: str, channel: str, room: str, author_id: str,
                       value: str, *, ttl_s: int) -> None:
        key = self._keys.slot(slot, tenant_id, channel, room, author_id)
        await self._r.set(key, _slot_value(value, self._limits), ex=whole(ttl_s, "ttl_s"))

    async def take_slot(self, slot: str, tenant_id: str, channel: str, room: str,
                        author_id: str) -> "Optional[str]":
        return _as_text(await self._r.getdel(
            self._keys.slot(slot, tenant_id, channel, room, author_id)))

    async def _owned(self, scan: KeyScan) -> "AsyncIterator[str]":
        """The keys ``scan`` owns, one at a time: the pattern only narrows the search."""
        async for raw in self._r.scan_iter(match=scan.pattern):
            key = _as_text(raw)
            if key is not None and scan.owns(key):
                yield key

    async def _drop(self, tenant_id: str, scans: "list[KeyScan]") -> int:
        """Delete every key one of ``scans`` owns, as it is found; how many LINES went. The scan never
        holds the keys in memory, and a key it returns twice is empty the second time."""
        gone = 0
        for scan in scans:
            async for key in self._owned(scan):
                if self._keys.is_lines_key(tenant_id, key):
                    gone += int(await self._r.llen(key) or 0)
                await self._r.delete(key)
        return gone

    async def purge_author(self, tenant_id: str, author_id: str) -> int:
        """One person out of every room of the tenant. Each list is rewritten by ONE script
        (:data:`_PURGE_AUTHOR`) that keeps the list's TTL, so an append lands before or after it and is
        never lost; the same script takes the ids of the bot's answers to them out of the id memory. A list
        that had no TTL, which no writer here leaves, is given a room's.

        The claims stay: they hold no text, and they keep a redelivery of a purged message from coming
        back. An id whose bot line had ALREADY left the list is not found here (the memory keeps nobody's
        name beside an id): it stays until its own TTL, the room's purge or the tenant's."""
        scans = self._keys.person_scans(tenant_id, author_id)
        gone = 0
        async for key in self._owned(self._keys.tenant_scans(tenant_id)[0]):
            if self._keys.is_lines_key(tenant_id, key):
                gone += int(await self._r.eval(_PURGE_AUTHOR, 2, key, self._keys.bot_ids_beside(key),
                                               id_text(author_id), self._limits.lines_ttl_s * 1000) or 0)
        await self._drop(tenant_id, scans)
        return gone

    async def purge_room(self, tenant_id: str, room: str) -> int:
        return await self._drop(tenant_id, self._keys.room_scans(tenant_id, room))

    async def purge_tenant(self, tenant_id: str) -> int:
        return await self._drop(tenant_id, self._keys.tenant_scans(tenant_id))


#: One room's list without a person's lines and the bot's answers to them, its TTL kept; and, out of the
#: room's id memory (KEYS[2]), every id of each BOT line that went. Atomic: Redis runs a script alone. A
#: line that does not decode is KEPT (nobody can say whose it is, and no reader is ever given it), and
#: what is returned is how many LINES went. The writes are one item each: a script has a small stack.
#:
#: The list never exists without a TTL: the first push is followed by a ``PEXPIRE``, with no condition. What
#: is left is ``PTTL``'s answer: ``0`` is less than a millisecond, and the list ends there and then; only
#: ``-1``, a list that had none, takes the room's own (ARGV[2], in milliseconds).
_PURGE_AUTHOR = """
local items = redis.call('LRANGE', KEYS[1], 0, -1)
if #items == 0 then return 0 end
local ttl = redis.call('PTTL', KEYS[1])
local keep = {}
local bot_ids = {}
for _, raw in ipairs(items) do
  local ok, d = pcall(cjson.decode, raw)
  if not (ok and type(d) == 'table'
          and (d['author_id'] == ARGV[1] or d['answered'] == ARGV[1])) then
    table.insert(keep, raw)
  elseif d['from_bot'] == true then
    if type(d['message_id']) == 'string' then table.insert(bot_ids, d['message_id']) end
    if type(d['bot_ids']) == 'table' then
      for _, bid in ipairs(d['bot_ids']) do
        if type(bid) == 'string' then table.insert(bot_ids, bid) end
      end
    end
  end
end
local gone = #items - #keep
if gone == 0 then return 0 end
if ttl < 0 then ttl = tonumber(ARGV[2]) end
for _, bid in ipairs(bot_ids) do redis.call('ZREM', KEYS[2], bid) end
redis.call('DEL', KEYS[1])
if ttl > 0 then
  for i, raw in ipairs(keep) do
    redis.call('RPUSH', KEYS[1], raw)
    if i == 1 then redis.call('PEXPIRE', KEYS[1], ttl) end
  end
end
return gone
"""
