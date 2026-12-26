"""
cogno_gateway.rooms.history — the long store a room may opt into: what is kept, for how long, and how it
is erased.

The COUNTERPART of :mod:`cogno_gateway.rooms.buffer`, and the two must not be confused. The buffer is
short and read only when the bot is called; this keeps the TEXT of a room's messages, who wrote them and
when, for as many days as the host says. Nothing of the past enters by itself: keeping starts the moment a
room turns it on.

**Two switches, both the literal ``True``.** The deployment's (``enabled``, a function the host gives
:class:`KeepingRoomBuffer`, asked on every write) and the room's own, which the store checks on every
write (:meth:`GroupHistoryStore.keep`).

**A room is a tenant, a channel and an id**, here as in the buffer: two channels may give two rooms the same
id, and neither ever reads, counts or erases the other's lines.

**What is kept**: one row per message, under the provider's id (that is what makes it once), with the
author and their KIND, the text, the time and, on a bot line, whom it answered. Never media, a vote or a
reaction. The text is masked by the host's ``redact`` BEFORE it is cut, so a number is never stored in half
because the cut fell inside it; a ``redact`` that fails keeps nothing.

**How long.** There is no default. Every retention is a number of days the host passes, and one that is not
a finite number above zero is refused: a row whose limit cannot be compared would live for ever, and a
limit of zero would erase the store.

**Erasing says what happened.** A purge that could not reach one of the stores is raised as
:class:`RoomPurgeError`, naming which; every store is tried before that. Nothing here reports a purge that
failed as one that found nothing.

**What was erased does not come back.** Only a message the buffer had not seen is written here, and the
buffer remembers its id (never its text) past the purge of a person or of a room
(:meth:`~cogno_gateway.rooms.buffer.RoomBuffer.claim`): a provider that delivers it again adds nothing to
either store, for ``RoomLimits.lines_ttl_s`` from the first delivery.

**Logging.** One line per write or read that failed, with the operation and the exception's class; one per
sweep that removed something, with the count. Never a line, a room, an author or a number.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, replace
from typing import (
    Any,
    Awaitable,
    Callable,
    Collection,
    Mapping,
    Optional,
    Protocol,
    Sequence,
    Tuple,
    runtime_checkable,
)

from cogno_gateway.rooms._numbers import finite, positive, whole
from cogno_gateway.rooms.buffer import RoomBuffer, RoomLine
from cogno_gateway.rooms.keys import RoomKeyError, channel_name, id_text

__all__ = [
    "AUTHOR_BOT",
    "AUTHOR_MEMBER",
    "AUTHOR_UNREGISTERED",
    "GROUP_NOT_FOUND",
    "GroupHistoryStore",
    "HISTORY_UNAVAILABLE",
    "HistoryLine",
    "HistoryReadLimits",
    "InMemoryGroupHistoryStore",
    "KEEP_HISTORY_INVALID",
    "KeepingRoomBuffer",
    "RoomHistoryChange",
    "RoomPurgeError",
    "RoomSwitches",
    "bot_audio_line",
    "bot_poll_line",
    "erase_room_history",
    "history_expiry_sweeper",
    "is_loaded",
    "keep_bot_line",
    "keep_dropped_author",
    "line_from_room",
    "masked_text",
    "read_room_history",
    "repeats_a_bot_line",
    "room_history",
    "room_history_status",
    "set_room_history",
]

log = logging.getLogger(__name__)

#: The KIND of a line's author: a member the host knows, the bot, or somebody it does not know, kept by the
#: id the channel gave.
AUTHOR_MEMBER = "member"
AUTHOR_BOT = "bot"
AUTHOR_UNREGISTERED = "unregistered"

_DAY_S = 86400.0
#: How much of one text is read for masking. Far past any message a channel delivers.
_READ_CHARS = 65_536


class RoomPurgeError(RuntimeError):
    """Part of a purge did not happen. ``stores`` names which, with each failure's class; what was reached is
    erased, and running the purge again is safe."""

    def __init__(self, stores: "Mapping[str, str]") -> None:
        self.stores = dict(stores)
        super().__init__("not erased: " + ", ".join(f"{s} ({why})" for s, why in self.stores.items()))


def _write_failed(op: str, error: str) -> None:
    log.warning("event=group_history_write_failed op=%s error=%s", op, error)


# ── one line ──────────────────────────────────────────────────────────────────────────────────────

def masked_text(text: str, *, redact: "Callable[[str], str]", max_chars: int) -> str:
    """The text as it is stored: masked by ``redact`` and then cut at ``max_chars``. A ``redact`` that does
    not return text is refused, because what it was given is what it was asked to hide."""
    whole(max_chars, "max_chars")
    raw = str(text or "")
    masked = redact(raw[:_READ_CHARS])
    if not isinstance(masked, str):
        raise TypeError("redact must return text")
    return masked if len(raw) <= max_chars else masked[:max_chars]


def bot_audio_line(text: str, tone: str = "", *, marker: str = "audio") -> str:
    """The line for an audio the bot sent: ``[<marker> · <tone>] <text>``. The clip is never stored, so the
    words that were spoken are what a later reader finds. ``marker`` is the word of the room's language."""
    said = str(tone or "").strip()
    head = f"[{marker} · {said}]" if said else f"[{marker}]"
    return f"{head} {str(text or '').strip()}".strip()


def bot_poll_line(question: str, options: "Sequence[str]", *, marker: str = "poll") -> str:
    """The line for a poll the bot sent: ``[<marker>] <question> — <option> / <option>``, or without the
    options when it has none."""
    head = f"[{marker}] {str(question or '').strip()}".strip()
    opts = " / ".join(s for o in (options or ()) if (s := str(o).strip()))
    return f"{head} — {opts}" if opts else head


@dataclass(frozen=True, repr=False)
class HistoryLine:
    """One stored message: where (``tenant_id``, ``channel``, ``group_id``), its provider id, who wrote it
    and of which KIND, the text ALREADY masked, when, and on a bot line whom it answered and which message
    it replied to. Its ``repr`` has no text and no id."""

    tenant_id: str
    group_id: str
    message_id: str
    channel: str
    author_user_id: str
    author_kind: str
    text: str
    at: float
    answered_user_id: str = ""
    in_reply_to: str = ""

    def __repr__(self) -> str:
        return f"HistoryLine(author_kind={self.author_kind!r}, chars={len(str(self.text))})"


def is_loaded(message_id: str, *, prefix: str) -> bool:
    """Does this id have the ``prefix`` the host gives the lines it loaded from an exported conversation?
    The id alone proves nothing: a live line's id is chosen by the sender's app."""
    if not prefix:
        raise ValueError("a blank prefix would name every line")
    return str(message_id).startswith(prefix)


def line_from_room(tenant_id: str, channel: str, group_id: str, line: RoomLine, *,
                   redact: "Callable[[str], str]", max_chars: int,
                   clock: "Callable[[], float]" = time.time) -> HistoryLine:
    """A room buffer's line as the row the store keeps. The bot's own line has no author and keeps whom it
    answered; a member's keeps their id and answers nobody."""
    is_bot = line.from_bot is True
    return HistoryLine(
        tenant_id=id_text(tenant_id), group_id=id_text(group_id), message_id=id_text(line.message_id),
        channel=channel_name(channel), author_user_id="" if is_bot else id_text(line.author_id),
        author_kind=AUTHOR_BOT if is_bot else AUTHOR_MEMBER,
        text=masked_text(line.text, redact=redact, max_chars=max_chars),
        at=float(line.ts or clock()), answered_user_id=id_text(line.answered) if is_bot else "",
        in_reply_to=id_text(line.in_reply_to) if is_bot else "")


# ── the store ─────────────────────────────────────────────────────────────────────────────────────

@runtime_checkable
class GroupHistoryStore(Protocol):
    """The long store. A tenant, a channel and a room in every question about a room; a tenant in every other.
    What this module passes to it is already text, whatever the host gave (a room's number, a person's), and
    a channel is in lower case: :func:`~cogno_gateway.rooms.keys.id_text` and
    :func:`~cogno_gateway.rooms.keys.channel_name`."""

    async def keep(self, line: HistoryLine) -> bool:
        """Store ONE line, once per (tenant, channel, room, message id), and only when the room's own switch
        is on."""
        ...

    async def stats(self, tenant_id: str, channel: str, group_id: str) -> "tuple[int, Optional[float]]":
        """How many lines the room has, and when the oldest is from."""
        ...

    async def read_room(self, tenant_id: str, channel: str, group_id: str, *, since: float, before: float,
                        limit: int, bot_only: bool = False) -> "list[RoomLine]":
        """The newest ``limit`` lines in ``[since, before)``, OLDEST first: the bot's, and those of people who
        are registered and enabled now, each under the name their registration has now."""
        ...

    async def rooms_of_author(self, tenant_id: str, author_user_id: str) -> "list[tuple[str, str]]":
        """In which rooms of the tenant this person has lines, whoever they are now: each a channel and a
        room."""
        ...

    async def loaded_state(self, tenant_id: str, channel: str,
                           group_id: str) -> "tuple[int, Optional[float]]":
        """How many lines were LOADED from an exported conversation, and when the first one kept live is
        from."""
        ...

    async def replace_loaded(self, tenant_id: str, channel: str, group_id: str,
                             lines: "Sequence[HistoryLine]") -> "Optional[tuple[int, int]]":
        """Put ``lines`` in the place of whatever was loaded before, all or nothing, already marked as read.
        ``(removed, stored)``, or ``None`` with nothing touched when the room keeps no history. A line
        whose id a live one already has is not stored."""
        ...

    async def purge_loaded(self, tenant_id: str, channel: str, group_id: str) -> int:
        """Erase what was loaded into the room, and nothing it kept live."""
        ...

    async def last_line_at(self, tenant_id: str, channel: str, group_id: str) -> "Optional[float]":
        """When ANYBODY last wrote, the bot and an unregistered author included."""
        ...

    async def unread_authors(self, tenant_id: str, channel: str, group_id: str, *, min_lines: int,
                             read_before: float) -> "list[str]":
        """Which members have ``min_lines`` unread lines or more and were not read at or after
        ``read_before``. Like the next two, only for a room that keeps history AND learns."""
        ...

    async def unread_by_author(self, tenant_id: str, channel: str, group_id: str, author_user_id: str, *,
                               limit: int) -> "list[RoomLine]":
        """ONE member's unread lines, oldest first. Nobody else's line is ever in it."""
        ...

    async def mark_read(self, tenant_id: str, channel: str, group_id: str, author_user_id: str,
                        message_ids: "Sequence[str]", *, at: float) -> int:
        """Mark that member's lines as read; how many were not already."""
        ...

    async def passes_since(self, tenant_id: str, *, since: float) -> int:
        """How many pairs of a person and a room of the tenant were read since then."""
        ...

    async def purge_room(self, tenant_id: str, channel: str, group_id: str) -> int:
        """Every line of ONE room, on its own channel. A purge refuses a blank id: it never answers 0 for
        nobody."""
        ...

    async def purge_room_id(self, tenant_id: str, group_id: str) -> int:
        """Every line of the tenant's rooms with this id, on every channel: what the purge of a room erases
        in the buffer (:meth:`~cogno_gateway.rooms.buffer.RoomBuffer.purge_room`)."""
        ...

    async def purge_author(self, tenant_id: str, author_user_id: str) -> int:
        """A person's lines and the bot's answers to them, in every room of the tenant."""
        ...

    async def purge_tenant(self, tenant_id: str) -> int:
        """Every line of the tenant."""
        ...

    async def expire(self, *, now: float, retention_days: float, loaded_retention_days: float) -> int:
        """Remove every line older than its retention, counted from the time of the MESSAGE."""
        ...


def _required(**ids: Any) -> None:
    """Refuse a blank id, by its name: a door that is not told whose it is opens for nobody."""
    for name, value in ids.items():
        if not id_text(value).strip():
            raise RoomKeyError(f"{name} is required")


#: A room (tenant, channel, id), and one line of it (the same, and the message's id).
_RoomKey = Tuple[str, str, str]
_LineKey = Tuple[str, str, str, str]


def _room_key(tenant_id: str, channel: str, group_id: str) -> _RoomKey:
    """The ONE spelling of a room, for whatever is written or asked about it."""
    return id_text(tenant_id), channel_name(channel), id_text(group_id)


def _as_text(line: HistoryLine) -> HistoryLine:
    """The line with every id as text and its channel in lower case, which is how it is looked for."""
    return replace(line, tenant_id=id_text(line.tenant_id), channel=channel_name(line.channel),
                   group_id=id_text(line.group_id), message_id=id_text(line.message_id),
                   author_user_id=id_text(line.author_user_id),
                   answered_user_id=id_text(line.answered_user_id), in_reply_to=id_text(line.in_reply_to))


class InMemoryGroupHistoryStore:
    """The store inside one process, for development and tests. The room's switches and the people's names,
    which a database joins from their own tables, are set by hand here.

    ``canonical_person`` is the host's canonical spelling of a person's id: a person stored under one
    spelling of their number is found and erased by the other. ``loaded_prefix`` is what the host puts in
    front of the id of a loaded line (:func:`is_loaded`)."""

    def __init__(self, *, canonical_person: "Callable[[str], str]", loaded_prefix: str) -> None:
        is_loaded("", prefix=loaded_prefix)
        self._canonical = canonical_person
        self._loaded_prefix = loaded_prefix
        #: Everything about a room is under its :func:`_room_key`; a line's key adds its message id.
        self._rows: "dict[_LineKey, HistoryLine]" = {}
        self._on: "set[_RoomKey]" = set()
        self._learn: "set[_RoomKey]" = set()
        self._people: "dict[tuple[str, str], str]" = {}
        self._read_at: "dict[_LineKey, float]" = {}

    # ── what a database has in other tables ──────────────────────────────────────────────────────
    def set_person(self, tenant_id: str, user_id: str, label: str, *, enabled: bool = True) -> None:
        """One registered person of the tenant; a disabled one has no name here, so their lines are not
        read."""
        _required(tenant_id=tenant_id, user_id=user_id)
        person = (id_text(tenant_id), id_text(user_id))
        if enabled is True:
            self._people[person] = label
        else:
            self._people.pop(person, None)

    def set_room_switch(self, tenant_id: str, channel: str, group_id: str, on: bool) -> None:
        """Does this room keep history?"""
        _required(tenant_id=tenant_id, channel=channel, group_id=group_id)
        (self._on.add if on is True else self._on.discard)(_room_key(tenant_id, channel, group_id))

    def set_learn_switch(self, tenant_id: str, channel: str, group_id: str, on: bool) -> None:
        """May this room's lines be read by the learning step?"""
        _required(tenant_id=tenant_id, channel=channel, group_id=group_id)
        (self._learn.add if on is True else self._learn.discard)(_room_key(tenant_id, channel, group_id))

    # ── the store ────────────────────────────────────────────────────────────────────────────────
    def _forms(self, user_id: str) -> "set[str]":
        """The spellings one person is stored under. A blank one is nobody's: it would match every line that
        has no author."""
        given = id_text(user_id)
        return {form for form in (given, self._canonical(given)) if form} if given else set()

    def _room(self, tenant_id: str, channel: str, group_id: str) -> "dict[_LineKey, HistoryLine]":
        """The lines of ONE room, by key: every question about a room is asked of this."""
        room = _room_key(tenant_id, channel, group_id)
        return {k: r for k, r in self._rows.items() if k[:3] == room}

    def _delete(self, keys: "Collection[_LineKey]") -> int:
        for k in keys:
            del self._rows[k]
            self._read_at.pop(k, None)          # the mark is a column of the row: it goes with it
        return len(keys)

    async def keep(self, line: HistoryLine) -> bool:
        _required(tenant_id=line.tenant_id, channel=line.channel, group_id=line.group_id)
        if finite(line.at) is None:
            raise ValueError("a line's time must be a finite number")
        row = _as_text(line)
        room = _room_key(row.tenant_id, row.channel, row.group_id)
        key = (*room, row.message_id)
        if room not in self._on or key in self._rows:
            return False
        self._rows[key] = row
        return True

    async def stats(self, tenant_id: str, channel: str, group_id: str) -> "tuple[int, Optional[float]]":
        ats = [r.at for r in self._room(tenant_id, channel, group_id).values()]
        return len(ats), min(ats, default=None)

    async def read_room(self, tenant_id: str, channel: str, group_id: str, *, since: float, before: float,
                        limit: int, bot_only: bool = False) -> "list[RoomLine]":
        if _room_key(tenant_id, channel, group_id) not in self._on or limit <= 0:
            return []
        out: "list[RoomLine]" = []
        for r in self._room(tenant_id, channel, group_id).values():
            if not since <= r.at < before:
                continue
            is_bot = r.author_kind == AUTHOR_BOT
            label = self._people.get((r.tenant_id, r.author_user_id), "")
            if not is_bot and (bot_only or r.author_kind != AUTHOR_MEMBER or not label):
                continue
            out.append(RoomLine(message_id=r.message_id, author_id=r.author_user_id,
                                author_label="" if is_bot else label, text=r.text, ts=r.at,
                                from_bot=is_bot))
        out.sort(key=lambda line: line.ts)
        return out[-limit:]

    async def rooms_of_author(self, tenant_id: str, author_user_id: str) -> "list[tuple[str, str]]":
        tenant, forms = id_text(tenant_id), self._forms(author_user_id)
        return sorted({k[1:3] for k, r in self._rows.items()
                       if k[0] == tenant and r.author_user_id in forms})

    def _is_loaded(self, key: _LineKey) -> bool:
        """The id AND the mark a load writes: a live line may have any id its sender's app chose."""
        return is_loaded(key[3], prefix=self._loaded_prefix) and self._read_at.get(key) == 0.0

    async def loaded_state(self, tenant_id: str, channel: str,
                           group_id: str) -> "tuple[int, Optional[float]]":
        room = self._room(tenant_id, channel, group_id)
        live = [r.at for k, r in room.items() if not self._is_loaded(k)]
        return len(room) - len(live), min(live, default=None)

    async def replace_loaded(self, tenant_id: str, channel: str, group_id: str,
                             lines: "Sequence[HistoryLine]") -> "Optional[tuple[int, int]]":
        room = _room_key(tenant_id, channel, group_id)
        if room not in self._on:
            return None
        if any(_room_key(line.tenant_id, line.channel, line.group_id) != room or finite(line.at) is None
               for line in lines):
            raise ValueError("every loaded line must be of this room and have a time")
        removed = await self.purge_loaded(tenant_id, channel, group_id)
        stored = 0
        for line in map(_as_text, lines):
            key = (*room, line.message_id)
            if key not in self._rows:
                self._rows[key] = line
                self._read_at[key] = 0.0
                stored += 1
        return removed, stored

    async def purge_loaded(self, tenant_id: str, channel: str, group_id: str) -> int:
        return self._delete([k for k in self._room(tenant_id, channel, group_id) if self._is_loaded(k)])

    def _learnable(self, tenant_id: str, channel: str,
                   group_id: str) -> "list[tuple[HistoryLine, Optional[float]]]":
        """The lines the learning step may read, each with when it was read (``None``: not yet)."""
        room = _room_key(tenant_id, channel, group_id)
        if room not in self._on or room not in self._learn:
            return []
        return [(r, self._read_at.get(k)) for k, r in self._room(tenant_id, channel, group_id).items()
                if r.author_kind == AUTHOR_MEMBER and self._people.get((r.tenant_id, r.author_user_id))]

    async def last_line_at(self, tenant_id: str, channel: str, group_id: str) -> "Optional[float]":
        return max((r.at for r in self._room(tenant_id, channel, group_id).values()), default=None)

    async def unread_authors(self, tenant_id: str, channel: str, group_id: str, *, min_lines: int,
                             read_before: float) -> "list[str]":
        marks: "dict[str, list[Optional[float]]]" = {}
        for r, mark in self._learnable(tenant_id, channel, group_id):
            marks.setdefault(r.author_user_id, []).append(mark)
        return sorted(who for who, at in marks.items()
                      if sum(m is None for m in at) >= min_lines
                      and all(m is None or m < read_before for m in at))

    async def unread_by_author(self, tenant_id: str, channel: str, group_id: str, author_user_id: str, *,
                               limit: int) -> "list[RoomLine]":
        if limit <= 0:
            return []
        author = id_text(author_user_id)
        rows = [r for r, mark in self._learnable(tenant_id, channel, group_id)
                if r.author_user_id == author and mark is None]
        rows.sort(key=lambda r: (r.at, r.message_id))
        return [RoomLine(message_id=r.message_id, author_id=r.author_user_id,
                         author_label=self._people[(r.tenant_id, r.author_user_id)], text=r.text, ts=r.at)
                for r in rows[:limit]]

    async def mark_read(self, tenant_id: str, channel: str, group_id: str, author_user_id: str,
                        message_ids: "Sequence[str]", *, at: float) -> int:
        n = 0
        room, author = _room_key(tenant_id, channel, group_id), id_text(author_user_id)
        for mid in message_ids:
            key = (*room, id_text(mid))
            row = self._rows.get(key)
            if (row is not None and row.author_kind == AUTHOR_MEMBER
                    and row.author_user_id == author and key not in self._read_at):
                self._read_at[key] = float(at)
                n += 1
        return n

    async def passes_since(self, tenant_id: str, *, since: float) -> int:
        tenant = id_text(tenant_id)
        return len({(k[1:3], self._rows[k].author_user_id) for k, at in self._read_at.items()
                    if k[0] == tenant and at >= since})

    async def purge_room(self, tenant_id: str, channel: str, group_id: str) -> int:
        _required(tenant_id=tenant_id, channel=channel, group_id=group_id)
        return self._delete(self._room(tenant_id, channel, group_id))

    async def purge_room_id(self, tenant_id: str, group_id: str) -> int:
        _required(tenant_id=tenant_id, group_id=group_id)
        where = (id_text(tenant_id), id_text(group_id))
        return self._delete([k for k in self._rows if (k[0], k[2]) == where])

    async def purge_author(self, tenant_id: str, author_user_id: str) -> int:
        _required(tenant_id=tenant_id, author_user_id=author_user_id)
        tenant, forms = id_text(tenant_id), self._forms(author_user_id)
        return self._delete([k for k, r in self._rows.items() if k[0] == tenant
                             and (r.author_user_id in forms or r.answered_user_id in forms)])

    async def purge_tenant(self, tenant_id: str) -> int:
        _required(tenant_id=tenant_id)
        tenant = id_text(tenant_id)
        return self._delete([k for k in self._rows if k[0] == tenant])

    async def expire(self, *, now: float, retention_days: float, loaded_retention_days: float) -> int:
        base = positive(now, "now")
        live = base - _DAY_S * positive(retention_days, "retention_days")
        loaded = base - _DAY_S * positive(loaded_retention_days, "loaded_retention_days")
        return self._delete([k for k, r in self._rows.items()
                             if r.at < (loaded if self._is_loaded(k) else live)])


# ── writing ───────────────────────────────────────────────────────────────────────────────────────

class KeepingRoomBuffer:
    """A :class:`~cogno_gateway.rooms.buffer.RoomBuffer` that ALSO feeds the long store.

    * :meth:`append` asks ``inner`` first and returns ITS answer; then, only for a line ``inner`` kept and
      only while ``enabled()`` is the literal ``True``, it writes the line to ``history``: a redelivery is
      not a second chance, or it would bring back what was purged in between. A line with no text keeps
      nothing. A write that fails is logged and changes nothing: the turn never pays for the long store.
    * the three ``purge_*`` try BOTH stores, always, whatever the switches say: a line kept while they were
      on must not be orphaned once they are off. Each returns ``inner``'s count.
      A store that failed is raised as :class:`RoomPurgeError`, after the other was tried.
      ``swallow_purge_errors=True`` hides a failure of the LONG store behind a log line and returns the
      count as if all were gone: whoever asked for the erasure is then told it happened when it did not.
    * every other method is ``inner``'s.

    ``redact`` masks personal data out of the text, and ``max_chars`` is where the stored text is cut."""

    def __init__(self, inner: RoomBuffer, history: GroupHistoryStore, *, enabled: "Callable[[], bool]",
                 redact: "Callable[[str], str]", max_chars: int, swallow_purge_errors: bool = False,
                 clock: "Callable[[], float]" = time.time) -> None:
        self._inner = inner
        self._store = history
        self._enabled = enabled
        self._redact = redact
        self._max = whole(max_chars, "max_chars")
        self._swallow = swallow_purge_errors is True
        self._clock = clock

    @property
    def history(self) -> GroupHistoryStore:
        """The long store this buffer feeds."""
        return self._store

    def keeping(self) -> bool:
        """Is the deployment keeping history right now? A switch that cannot be read is off."""
        try:
            return self._enabled() is True
        except Exception as exc:  # noqa: BLE001 — not known to be on → nothing is kept
            _write_failed("enabled", type(exc).__name__)
            return False

    async def keep_text(self, *, tenant_id: str, channel: str, group_id: str, message_id: str,
                        author_user_id: str, author_kind: str, text: str,
                        answered_user_id: str = "") -> None:
        """Write one line STRAIGHT to the long store, past the room's buffer, under the same switches and
        the same masking. Never raises.

        The buffer hears only the message's id: a line whose claim was already taken is a redelivery and is
        not written, and neither is one whose claim could not be asked for. The bot's own line takes none:
        its sends are nobody's to redeliver, and :func:`~cogno_gateway.rooms.helpers.record_bot_send` may
        have claimed the same id."""
        if not self.keeping():
            return
        try:
            row = _as_text(HistoryLine(
                tenant_id=tenant_id, group_id=group_id, message_id=message_id, channel=channel,
                author_user_id=author_user_id, author_kind=author_kind,
                text=masked_text(text, redact=self._redact, max_chars=self._max), at=self._clock(),
                answered_user_id=answered_user_id))
            if author_kind == AUTHOR_BOT or await self._inner.claim(tenant_id, channel, group_id, row.message_id):
                await self._store.keep(row)
        except Exception as exc:  # noqa: BLE001 — the long store never costs what already happened
            _write_failed("keep", type(exc).__name__)

    async def append(self, tenant_id: str, channel: str, room: str, line: RoomLine) -> bool:
        kept = await self._inner.append(tenant_id, channel, room, line)
        if kept and self.keeping():
            try:
                row = line_from_room(tenant_id, channel, room, line, redact=self._redact,
                                     max_chars=self._max, clock=self._clock)
                if row.text:
                    await self._store.keep(row)
            except Exception as exc:  # noqa: BLE001 — the long store never costs the turn
                _write_failed("keep", type(exc).__name__)
        return kept

    async def _purge_both(self, op: str, *ids: str, stored_op: str = "") -> int:
        failed: "dict[str, str]" = {}
        gone = 0
        try:
            gone = await getattr(self._inner, op)(*ids)
        except Exception as exc:  # noqa: BLE001 — the other store is still tried
            failed["buffer"] = type(exc).__name__
        try:
            await getattr(self._store, stored_op or op)(*map(id_text, ids))
        except Exception as exc:  # noqa: BLE001 — see swallow_purge_errors
            _write_failed(op, type(exc).__name__)
            if not self._swallow:
                failed["history"] = type(exc).__name__
        if failed:
            raise RoomPurgeError(failed)
        return gone

    async def purge_author(self, tenant_id: str, author_id: str) -> int:
        return await self._purge_both("purge_author", tenant_id, author_id)

    async def purge_room(self, tenant_id: str, room: str) -> int:
        return await self._purge_both("purge_room", tenant_id, room, stored_op="purge_room_id")

    async def purge_tenant(self, tenant_id: str) -> int:
        return await self._purge_both("purge_tenant", tenant_id)

    # ── inner's ──────────────────────────────────────────────────────────────────────────────────
    async def claim(self, tenant_id: str, channel: str, room: str, message_id: str) -> bool:
        return await self._inner.claim(tenant_id, channel, room, message_id)

    async def recent(self, tenant_id: str, channel: str, room: str, *,
                     limit: "Optional[int]" = None) -> "list[RoomLine]":
        return await self._inner.recent(tenant_id, channel, room, limit=limit)

    async def is_bot_message(self, tenant_id: str, channel: str, room: str, stanza_id: str) -> bool:
        return await self._inner.is_bot_message(tenant_id, channel, room, stanza_id)

    async def bot_sent_within(self, tenant_id: str, channel: str, room: str, seconds: float) -> bool:
        return await self._inner.bot_sent_within(tenant_id, channel, room, seconds)

    async def note_offtopic(self, tenant_id: str, channel: str, room: str, author_id: str) -> int:
        return await self._inner.note_offtopic(tenant_id, channel, room, author_id)

    async def is_muted(self, tenant_id: str, channel: str, room: str, author_id: str) -> bool:
        return await self._inner.is_muted(tenant_id, channel, room, author_id)

    async def note_dm_offtopic(self, tenant_id: str, channel: str, user_id: str) -> int:
        return await self._inner.note_dm_offtopic(tenant_id, channel, user_id)

    async def is_dm_muted(self, tenant_id: str, channel: str, user_id: str) -> bool:
        return await self._inner.is_dm_muted(tenant_id, channel, user_id)

    async def put_slot(self, slot: str, tenant_id: str, channel: str, room: str, author_id: str,
                       value: str, *, ttl_s: int) -> None:
        await self._inner.put_slot(slot, tenant_id, channel, room, author_id, value, ttl_s=ttl_s)

    async def take_slot(self, slot: str, tenant_id: str, channel: str, room: str,
                        author_id: str) -> "Optional[str]":
        return await self._inner.take_slot(slot, tenant_id, channel, room, author_id)


async def keep_dropped_author(buffer: object, *, tenant_id: str, channel: str, group_id: str,
                              message_id: str, author_user_id: str, author_kind: str, text: str) -> None:
    """Keep a line the ROOM never heard: a host that does not let an unknown author into the room's context
    may still store what they wrote, by the id the channel gave, so that registering them later finds it.
    Only the long store gets the line, and the room's buffer no more than the message's id
    (:meth:`KeepingRoomBuffer.keep_text`); a buffer that keeps no history, or an author with no id, keeps
    nothing. Never raises."""
    if isinstance(buffer, KeepingRoomBuffer) and author_user_id:
        await buffer.keep_text(tenant_id=tenant_id, channel=channel, group_id=group_id,
                               message_id=message_id, author_user_id=author_user_id,
                               author_kind=author_kind, text=text)


async def keep_bot_line(buffer: object, *, tenant_id: str, channel: str, group_id: str, message_id: str,
                        text: str, answered_user_id: str = "") -> None:
    """Keep the TEXT of something the bot sent that leaves no text in the room's buffer: an audio
    (:func:`bot_audio_line`) or a poll (:func:`bot_poll_line`). Only the long store is written, and nothing
    without a text and a message id. Never raises."""
    if isinstance(buffer, KeepingRoomBuffer) and text and message_id:
        await buffer.keep_text(tenant_id=tenant_id, channel=channel, group_id=group_id,
                               message_id=message_id, author_user_id="", author_kind=AUTHOR_BOT,
                               text=text, answered_user_id=answered_user_id)


# ── reading ───────────────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class HistoryReadLimits:
    """How much of the past one read brings: how far back (``days``), how many ``lines`` and how many
    ``chars`` once drawn, the newest winning; and, for the bot's own lines, how far back and how many."""

    days: float
    lines: int
    chars: int
    bot_days: float
    bot_lines: int

    def __post_init__(self) -> None:
        for name in ("days", "bot_days"):
            positive(getattr(self, name), name)
        for name in ("lines", "chars", "bot_lines"):
            whole(getattr(self, name), name)


async def room_history(buffer: object, *, tenant_id: str, channel: str, group_id: str, keep_history: bool,
                       before: float, limits: HistoryReadLimits, row: "Callable[[RoomLine], str]",
                       bot_only: bool = False) -> "list[RoomLine]":
    """The room's OLDER conversation, oldest first, or ``[]``, which is what every refusal and every failure
    is.

    ``before`` is the time of the oldest line the turn already carries, so no line is drawn twice. It needs a
    :class:`KeepingRoomBuffer` whose switch is on, and the room's own ``keep_history`` as the literal
    ``True``. ``row`` draws a line the way the host will, which is what the ceiling of characters is
    measured on.

    ``bot_only=True`` reads the bot's own lines, for :func:`repeats_a_bot_line`: they have no ceiling of
    characters, because no model reads them."""
    try:
        return await read_room_history(buffer, tenant_id=tenant_id, channel=channel, group_id=group_id,
                                       keep_history=keep_history, before=before, limits=limits, row=row,
                                       bot_only=bot_only)
    except Exception as exc:  # noqa: BLE001 — a history that cannot be read is no history
        log.warning("event=group_history_read_failed op=read error=%s", type(exc).__name__)
        return []


async def read_room_history(buffer: object, *, tenant_id: str, channel: str, group_id: str,
                            keep_history: bool, before: float, limits: HistoryReadLimits,
                            row: "Callable[[RoomLine], str]", bot_only: bool = False) -> "list[RoomLine]":
    """:func:`room_history` for a caller that must tell a store that failed from a room with no past: whatever
    fails here is raised. A refusal is still ``[]``."""
    if not isinstance(buffer, KeepingRoomBuffer) or keep_history is not True or not buffer.keeping():
        return []
    days = limits.bot_days if bot_only else limits.days
    lines = list(await buffer.history.read_room(
        id_text(tenant_id), channel_name(channel), id_text(group_id), since=float(before) - days * _DAY_S,
        before=float(before), limit=limits.bot_lines if bot_only else limits.lines, bot_only=bot_only))
    if bot_only:
        return lines
    kept: "list[RoomLine]" = []
    size = 0
    for line in reversed(lines):                      # the newest first: they win the ceiling
        size += len(row(line)) + 1                    # the row as it is drawn, and its line break
        if size > limits.chars:
            break
        kept.append(line)
    kept.reverse()
    return kept


def repeats_a_bot_line(text: str, lines: "Sequence[RoomLine]", *,
                       content_words: "Callable[[str], Collection[str]]", overlap: float) -> bool:
    """Does ``text`` say again what ONE of the bot's lines already said? At least ``overlap`` (a share, above
    0 and up to 1) of its content words are in that line. ``content_words`` is the host's reading of a text
    without its function words. A member's line never counts, and a text with no content word repeats
    nothing."""
    share = positive(overlap, "overlap")
    if share > 1:
        raise ValueError("overlap is a share: at most 1")
    words = set(content_words(text))
    if not words:
        return False
    return any(len(words & set(content_words(line.text))) / len(words) >= share
               for line in lines if line.from_bot)


# ── the switch, and the erasure ───────────────────────────────────────────────────────────────────

#: The CLOSED refusals of a :class:`RoomHistoryChange`: the deployment keeps no history, the value was not
#: a bool, the tenant has no such room.
HISTORY_UNAVAILABLE = "group_history_unavailable"
KEEP_HISTORY_INVALID = "keep_history_invalid"
GROUP_NOT_FOUND = "group_not_found"

#: One more thing to erase with a room's lines: ``await erase(tenant_id, channel, group_id)``.
RoomEraser = Callable[[str, str, str], Awaitable[Any]]


class RoomSwitches(Protocol):
    """Where a room's own switch lives. A room has ``channel``, ``group_id`` and ``keep_history``."""

    async def list_groups(self, tenant_id: str) -> "Sequence[Any]": ...

    async def update_policy(self, tenant_id: str, channel: str, group_id: str,
                            patch: "Mapping[str, Any]") -> "Optional[Any]": ...


@dataclass(frozen=True)
class RoomHistoryChange:
    """What :func:`set_room_history` did. ``ok`` false carries a CLOSED ``reason``; ``ok`` true carries the
    switch before and after, and how many lines the erasure removed: ``None`` when there was no store to
    ask, never a 0 nobody counted."""

    ok: bool
    reason: str = ""
    before: bool = False
    after: bool = False
    erased: "Optional[int]" = 0


async def erase_room_history(history: "Optional[GroupHistoryStore]", tenant_id: str, channel: str,
                             group_id: str, *, erasers: "Mapping[str, RoomEraser]") -> "Optional[int]":
    """Erase every kept line of ONE room and, after the lines, whatever else the host derived from them: each
    of ``erasers``, by name (``{}`` says there is nothing). Returns how many LINES went, ``None`` without a
    store.

    Every one is tried; the ones that failed are raised together as :class:`RoomPurgeError`."""
    _required(tenant_id=tenant_id, channel=channel, group_id=group_id)
    tenant_id, channel, group_id = _room_key(tenant_id, channel, group_id)
    failed: "dict[str, str]" = {}
    erased: "Optional[int]" = None
    if history is not None:
        try:
            erased = int(await history.purge_room(tenant_id, channel, group_id))
        except Exception as exc:  # noqa: BLE001 — raised below, after the others were tried
            failed["history"] = type(exc).__name__
    for name, erase in erasers.items():
        try:
            await erase(tenant_id, channel, group_id)
        except Exception as exc:  # noqa: BLE001 — same
            failed[name] = type(exc).__name__
    if failed:
        raise RoomPurgeError(failed)
    return erased


async def set_room_history(rooms: RoomSwitches, history: "Optional[GroupHistoryStore]", tenant_id: str,
                           channel: str, group_id: str, on: bool, *, available: bool,
                           erasers: "Mapping[str, RoomEraser]",
                           on_changed: "Callable[[str], Any]") -> RoomHistoryChange:
    """Turn a room's history on or off: the ONE mechanism every surface of the host shares.

    ``on`` must be a REAL bool and ``available`` (does this deployment keep history at all?) the literal
    ``True``; whether this person may change it is the caller's to have checked. Turning it OFF also ERASES
    what was kept (:func:`erase_room_history`, with the same ``erasers``).

    ``on_changed(tenant_id)`` drops whatever the host cached about the tenant's rooms. It runs as soon as the
    switch moved, before the erasure, so an erasure that fails never leaves the room keeping lines behind an
    old copy of its switch; and the erasure runs whatever ``on_changed`` did. A failure of either is
    raised."""
    if not isinstance(on, bool):
        return RoomHistoryChange(ok=False, reason=KEEP_HISTORY_INVALID)
    if available is not True:
        return RoomHistoryChange(ok=False, reason=HISTORY_UNAVAILABLE)
    prior = None
    room = tenant_id, channel, group_id = _room_key(tenant_id, channel, group_id)
    if all(room):
        prior = next((g for g in await rooms.list_groups(tenant_id)
                      if _room_key(tenant_id, g.channel, g.group_id) == room), None)
    if prior is None:
        return RoomHistoryChange(ok=False, reason=GROUP_NOT_FOUND)
    before = bool(getattr(prior, "keep_history", False))
    updated = await rooms.update_policy(tenant_id, channel, group_id, {"keep_history": on})
    if updated is None:
        return RoomHistoryChange(ok=False, reason=GROUP_NOT_FOUND)
    erased: "Optional[int]" = 0
    try:
        on_changed(tenant_id)
    finally:
        if not on:
            erased = await erase_room_history(history, tenant_id, channel, group_id, erasers=erasers)
    return RoomHistoryChange(ok=True, before=before, after=bool(getattr(updated, "keep_history", on)),
                             erased=erased)


async def room_history_status(history: "Optional[GroupHistoryStore]", tenant_id: str, channel: str,
                              group_id: str, *, keep_history: bool) -> "dict[str, Any]":
    """What a panel shows: the room's switch (passed in: it is the room's, not this store's), how many
    ``lines`` are kept and ``since`` when. Both are ``None``, never ``0``, when there is no store or it cannot
    be read."""
    lines: "Optional[int]" = None
    since: "Optional[float]" = None
    if history is not None:
        try:
            count, oldest = await history.stats(*_room_key(tenant_id, channel, group_id))
            lines, since = int(count), oldest
        except Exception as exc:  # noqa: BLE001 — a failure is not known, never zero
            log.warning("event=group_history_read_failed op=status error=%s", type(exc).__name__)
            lines, since = None, None
    return {"keep_history": bool(keep_history), "lines": lines, "since": since}


def history_expiry_sweeper(store: GroupHistoryStore, *, retention_days: float,
                           loaded_retention_days: float) -> "Callable[[float], Awaitable[int]]":
    """The retention as a step for the host's housekeeping loop: ``await sweep(now)``. It is the promise made
    when a line was kept, so no switch gates it. Both retentions are checked here, where the host builds it,
    and not in the middle of the night."""
    positive(retention_days, "retention_days")
    positive(loaded_retention_days, "loaded_retention_days")

    async def sweep_group_history(now_s: float) -> int:
        removed = int(await store.expire(now=now_s, retention_days=retention_days,
                                         loaded_retention_days=loaded_retention_days))
        if removed:
            log.info("event=group_history_expired count=%d", removed)
        return removed

    return sweep_group_history
