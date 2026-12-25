"""
cogno_gateway.rooms.keys — the key of everything a room keeps, and the table a purge walks.

Every key is ``<family>:<tenant>:<channel>:…``: the family says what the key holds, the tenant is
always the second segment, and what follows depends on the family's *shape*. Two things make that a
boundary and not a convention.

**An id cannot be mistaken for two.** Segments are joined with ``:``, and an id is text somebody else
chose, so an id that carries the separator could land on another tenant's or another room's key. Each
id is therefore written with ``:``, ``%`` and the characters a Redis pattern reads (``* ? [ ] \\``)
percent-encoded: ``a:b`` is ``a%3Ab``. The encoding is reversible, so two different ids are two
different segments, and an id without any of those characters is written exactly as it is. An id that is
missing or blank is refused with :class:`RoomKeyError`, because every caller that lost its id would
otherwise share one key.

**A purge checks each key before it deletes it.** :class:`KeyScan` gives the pattern to ask Redis with
AND the exact test: the pattern only narrows the search, :meth:`KeyScan.owns` decides.

**The table is complete or the object does not exist.** ``families`` has no default: whatever else a
host writes beside the buffer (a counter, a mark, a queue of held messages) is declared there as a
:class:`KeyFamily`, or a purge would leave it behind in silence. "Nothing else" is said with ``()``.
Such a family is written with :meth:`RoomKeys.family_key`, which refuses one that is not in the table.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Optional

__all__ = [
    "KeyFamily",
    "KeyScan",
    "PERSON",
    "ROOM",
    "ROOM_PERSON",
    "RoomKeyError",
    "RoomKeys",
    "SHAPES",
    "TENANT",
    "channel_name",
]

#: The shapes of a family, after ``<family>:<tenant>:``.
ROOM = "room"                  #: ``<channel>:<room>`` — one key per room
ROOM_PERSON = "room_person"    #: ``<channel>:<room>:<person>`` — one key per member of a room
PERSON = "person"              #: ``<channel>:…:<person>`` — a private chat: no room in it
TENANT = "tenant"              #: anything else — only the tenant's own purge can find it
SHAPES = frozenset({ROOM, ROOM_PERSON, PERSON, TENANT})

#: The room's lines: a :data:`ROOM` family that also holds the once-only claims,
#: ``<channel>:<room>:id:<message id>``. The buffer's own, never declared by a host.
_LINES = "lines"
_CLAIM = "id"

_BOT_IDS = "_botids"
_OFFTOPIC = "_offtopic"
_MUTE = "_mute"
_OWN_SUFFIXES = frozenset({_BOT_IDS, _OFFTOPIC, _MUTE})

#: ``%`` first: encoding it is what makes the encoding reversible.
_ENCODED = {"%": "%25", ":": "%3A", "*": "%2A", "?": "%3F", "[": "%5B", "]": "%5D", "\\": "%5C"}
_ENCODE = str.maketrans(_ENCODED)
_GLOB_ESCAPE = str.maketrans({c: "\\" + c for c in "*?[]\\"})

_PREFIX = re.compile(r"[A-Za-z0-9_.\-]+(?::[A-Za-z0-9_.\-]+)*")
_SLOT = re.compile(r"[a-z0-9]+(?:_[a-z0-9]+)*")


class RoomKeyError(ValueError):
    """An id that cannot be part of a key. Says WHICH one, never its value."""


def channel_name(channel: Any) -> str:
    """A channel as everything a room keeps spells it: in lower case, ``""`` for ``None``. It is a name of
    this library's and not an id somebody chose, so «Telegram» and «telegram» are one channel."""
    return "" if channel is None else str(channel).lower()


@dataclass(frozen=True)
class KeyFamily:
    """One family of keys a purge has to reach: the ``prefix`` it lives under and its ``shape``
    (:data:`SHAPES`), which is what tells a purge where the room and the person are.

    ``canonical_person`` is for a family whose keys carry the person in the host's canonical spelling
    (a phone typed in several ways is one contact): the purge of a person then deletes both the id as
    it was given and its canonical form."""

    prefix: str
    shape: str
    canonical_person: bool = False

    def __post_init__(self) -> None:
        _check_prefix(self.prefix)
        if self.shape not in SHAPES:
            raise ValueError("a key family's shape must be one of SHAPES")
        if self.canonical_person is not True and self.canonical_person is not False:
            raise ValueError("canonical_person must be a bool")


@dataclass(frozen=True, repr=False)
class KeyScan:
    """Which keys of a family belong to somebody: ``pattern`` narrows a ``SCAN``, :meth:`owns` decides.

    A key is deleted, counted or rewritten only after :meth:`owns` said yes. It has no ``repr`` of its
    own on purpose: the ids of people are in it."""

    pattern: str
    head: str
    shape: str
    raw: bool
    room: "Optional[str]" = None
    person: "Optional[str]" = None

    def owns(self, key: str) -> bool:
        """Is ``key`` one of these? Exact: the family, the tenant, and the room or the person."""
        if not key.startswith(self.head):
            return False
        rest = key[len(self.head):]
        if self.room is None and self.person is None:
            return True
        if self.raw:
            return self._owns_raw(rest)
        parts = rest.split(":")
        if self.person is not None:
            if self.shape == ROOM_PERSON:
                return len(parts) == 3 and parts[2] == self.person
            return len(parts) >= 2 and parts[-1] == self.person
        if self.shape == ROOM_PERSON:
            return len(parts) == 3 and parts[1] == self.room
        return len(parts) == 2 and parts[1] == self.room

    def _owns_raw(self, rest: str) -> bool:
        if self.person is not None:
            return rest.endswith(f":{self.person}")
        if self.shape == ROOM_PERSON:
            return f":{self.room}:" in rest
        if self.shape == _LINES and f":{_CLAIM}:" in rest:
            return False
        return rest.endswith(f":{self.room}")


class RoomKeys:
    """The keys of one deployment's rooms. Every argument is the host's: nothing here has a default
    that could quietly name somebody else's keys.

    * ``room_prefix`` — the prefix of the room families: ``<room_prefix>`` holds the lines and their
      claims, ``<room_prefix>_botids``, ``<room_prefix>_offtopic`` and ``<room_prefix>_mute`` the rest,
      and ``<room_prefix>_<slot>`` one family per declared slot;
    * ``private_prefix`` — the prefix of the two families of a private chat, which has no room;
    * ``families`` — EVERY other family written for the same tenants, so that the purges reach it;
    * ``slots`` — the names of the one-shot values the buffer keeps per member
      (:meth:`~cogno_gateway.rooms.buffer.RoomBuffer.put_slot`); one that is not declared is refused;
    * ``canonical_person`` — the host's canonical spelling of a person's id; needed as soon as one
      family declares ``canonical_person``.

    ``raw_ids=True`` joins the ids exactly as they come and accepts a blank one. It is NOT SAFE: an id
    that carries ``:`` can then name another room's or another tenant's key, and every caller without
    an id shares one. It exists for a deployment whose stored keys were written that way, and only
    where the host already proves that no id carries a separator."""

    def __init__(self, *, room_prefix: str, private_prefix: str, families: "Iterable[KeyFamily]",
                 slots: "Iterable[str]" = (),
                 canonical_person: "Optional[Callable[[str], str]]" = None,
                 raw_ids: bool = False) -> None:
        self._room = _check_prefix(room_prefix)
        self._private = _check_prefix(private_prefix)
        self._raw = raw_ids is True
        if isinstance(slots, str):
            raise ValueError("slots must be a collection of names, not one string")
        self._slots = tuple(slots)
        for slot in self._slots:
            if not isinstance(slot, str) or not _SLOT.fullmatch(slot) or f"_{slot}" in _OWN_SUFFIXES:
                raise ValueError("a slot's name is lower-case words joined by _, and not a family "
                                 "the buffer already has")
        foreign = tuple(families)
        if any(not isinstance(f, KeyFamily) for f in foreign):
            raise ValueError("families must hold KeyFamily values")
        self._canonical = canonical_person
        if canonical_person is None and any(f.canonical_person for f in foreign):
            raise ValueError("a family with canonical_person needs the canonical_person function")
        self._lines_prefix = self._room
        self.room_families: "tuple[KeyFamily, ...]" = (
            KeyFamily(self._room + _BOT_IDS, ROOM),
            KeyFamily(self._room + _OFFTOPIC, ROOM_PERSON),
            KeyFamily(self._room + _MUTE, ROOM_PERSON),
            *(KeyFamily(f"{self._room}_{slot}", ROOM_PERSON) for slot in self._slots),
        )
        self.private_families: "tuple[KeyFamily, ...]" = (
            KeyFamily(self._private + _OFFTOPIC, PERSON),
            KeyFamily(self._private + _MUTE, PERSON),
        )
        self.foreign_families = foreign
        heads = [f"{p}:" for p in self.prefixes()]
        for i, head in enumerate(heads):
            if any(j != i and other.startswith(head) for j, other in enumerate(heads)):
                raise ValueError("two key families share the same space")

    # ── the table ────────────────────────────────────────────────────────────────────────────────
    @property
    def families(self) -> "tuple[KeyFamily, ...]":
        """Every family but the lines': the buffer's own, then the host's."""
        return self.room_families + self.private_families + self.foreign_families

    def prefixes(self) -> "tuple[str, ...]":
        """The prefix of every family a purge of the tenant erases, the lines' first."""
        return (self._lines_prefix, *(f.prefix for f in self.families))

    # ── the ids ──────────────────────────────────────────────────────────────────────────────────
    def _segment(self, value: Any, what: str) -> str:
        if self._raw:
            return f"{value}"
        if isinstance(value, int) and not isinstance(value, bool):
            try:
                value = str(value)
            except ValueError:                  # thousands of digits: no id
                value = None
        if not isinstance(value, str) or not value.strip():
            raise RoomKeyError(f"the {what} id is missing")
        return value.translate(_ENCODE)

    def _head(self, prefix: str, tenant_id: str) -> str:
        return f"{prefix}:{self._segment(tenant_id, 'tenant')}:"

    def _key(self, prefix: str, tenant_id: str, channel: str, *rest: "tuple[str, Any]") -> str:
        head = self._head(prefix, tenant_id)
        family = channel.lower() if isinstance(channel, str) else (channel or "")
        tail = [self._segment(value, what) for what, value in rest]
        return head + ":".join([self._segment(family, "channel"), *tail])

    # ── one builder per thing kept ───────────────────────────────────────────────────────────────
    def lines(self, tenant_id: str, channel: str, room: str) -> str:
        """The room's recent lines."""
        return self._key(self._lines_prefix, tenant_id, channel, ("room", room))

    def claim(self, tenant_id: str, channel: str, room: str, message_id: str) -> str:
        """The once-only claim of one message. The message id is the last thing in the key and is
        written as the provider gave it: nothing follows it that it could be mistaken for."""
        return f"{self.lines(tenant_id, channel, room)}:{_CLAIM}:{message_id}"

    def bot_ids(self, tenant_id: str, channel: str, room: str) -> str:
        """The ids of the bot's own messages in the room."""
        return self._key(self._room + _BOT_IDS, tenant_id, channel, ("room", room))

    def bot_ids_beside(self, lines_key: str) -> str:
        """The :meth:`bot_ids` key of the room whose :meth:`lines` key is ``lines_key``."""
        return self._room + _BOT_IDS + lines_key[len(self._lines_prefix):]

    def offtopic(self, tenant_id: str, channel: str, room: str, person: str) -> str:
        """The off-topic counter of one member in one room."""
        return self._key(self._room + _OFFTOPIC, tenant_id, channel, ("room", room),
                         ("person", person))

    def mute(self, tenant_id: str, channel: str, room: str, person: str) -> str:
        """The pause of one member in one room."""
        return self._key(self._room + _MUTE, tenant_id, channel, ("room", room), ("person", person))

    def slot(self, slot: str, tenant_id: str, channel: str, room: str, person: str) -> str:
        """The one-shot value ``slot`` of one member in one room."""
        if slot not in self._slots:
            raise ValueError("this slot was not declared")
        return self._key(f"{self._room}_{slot}", tenant_id, channel, ("room", room),
                         ("person", person))

    def dm_offtopic(self, tenant_id: str, channel: str, person: str) -> str:
        """The off-topic counter of one contact in their private chat."""
        return self._key(self._private + _OFFTOPIC, tenant_id, channel, ("person", person))

    def dm_mute(self, tenant_id: str, channel: str, person: str) -> str:
        """The pause of one contact in their private chat."""
        return self._key(self._private + _MUTE, tenant_id, channel, ("person", person))

    def family_key(self, prefix: str, tenant_id: str, channel: str, *rest: Any) -> str:
        """The key of a family the host declared, with its ids written like every other: what makes
        the purges find it. ``rest`` is what the family's shape asks for after the channel, and a
        prefix that is not in ``families`` is refused: a purge would never reach it."""
        family = next((f for f in self.foreign_families if f.prefix == prefix), None)
        if family is None:
            raise ValueError("this key family was not declared")
        fits = {ROOM: len(rest) == 1, ROOM_PERSON: len(rest) == 2, PERSON: len(rest) >= 1, TENANT: True}
        if not fits[family.shape]:
            raise ValueError("these parts do not fit the family's shape")
        return self._key(prefix, tenant_id, channel, *(("key", part) for part in rest))

    # ── what a purge asks for ────────────────────────────────────────────────────────────────────
    def _scan(self, prefix: str, shape: str, tenant_id: str, tail: str, *,
              room: "Optional[str]" = None, person: "Optional[str]" = None) -> KeyScan:
        head = self._head(prefix, tenant_id)
        return KeyScan(pattern=head.translate(_GLOB_ESCAPE) + tail, head=head, shape=shape,
                       raw=self._raw, room=room, person=person)

    def tenant_scans(self, tenant_id: str) -> "list[KeyScan]":
        """Every key of the tenant, in every family; the lines' (with their claims) first."""
        return [self._scan(self._lines_prefix, _LINES, tenant_id, "*"),
                *(self._scan(f.prefix, f.shape, tenant_id, "*") for f in self.families)]

    def is_lines_key(self, tenant_id: str, key: str) -> bool:
        """Is ``key`` the LINES of one of the tenant's rooms, and not a claim or another family's?"""
        head = self._head(self._lines_prefix, tenant_id)
        if not key.startswith(head):
            return False
        rest = key[len(head):]
        return f":{_CLAIM}:" not in rest if self._raw else rest.count(":") == 1

    def room_scans(self, tenant_id: str, room: str) -> "list[KeyScan]":
        """One room's keys, on every channel; the lines' first. The claims are not in it (they hold no
        text, and they keep a redelivered message from coming back), and neither is any family that
        has no room."""
        wanted = self._segment(room, "room")
        match = wanted.translate(_GLOB_ESCAPE)
        out = [self._scan(self._lines_prefix, _LINES, tenant_id, f"*:{match}", room=wanted)]
        for f in self.families:
            if f.shape == ROOM:
                out.append(self._scan(f.prefix, f.shape, tenant_id, f"*:{match}", room=wanted))
            elif f.shape == ROOM_PERSON:
                out.append(self._scan(f.prefix, f.shape, tenant_id, f"*:{match}:*", room=wanted))
        return out

    def person_scans(self, tenant_id: str, person: str) -> "list[KeyScan]":
        """The keys that ARE about one person, in every room and in private. The lines are not here:
        a line is found by its author, not by its key."""
        given = self._segment(person, "person")
        out: "list[KeyScan]" = []
        for f in self.families:
            if f.shape not in (ROOM_PERSON, PERSON):
                continue
            forms = [given]
            if f.canonical_person and self._canonical is not None:
                canonical = self._canonical(str(person))
                if canonical and self._segment(canonical, "person") not in forms:
                    forms.append(self._segment(canonical, "person"))
            for form in forms:
                out.append(self._scan(f.prefix, f.shape, tenant_id,
                                      f"*:{form.translate(_GLOB_ESCAPE)}", person=form))
        return out

    def names_nobody(self, *ids: Any) -> bool:
        """With ``raw_ids`` only: one of the ids is blank, so there is nothing to purge. Otherwise a
        blank id is refused where the key is built, and this is always ``False``."""
        return self._raw and any(not i for i in ids)


def _check_prefix(prefix: Any) -> str:
    if not isinstance(prefix, str) or not _PREFIX.fullmatch(prefix):
        raise ValueError("a key prefix is letters, digits, _ . - and single colons between them")
    return prefix
