"""
cogno_gateway.groups.door — which rooms may reach a turn, who may call the bot in one, and how much of the
room's daily cap a turn may see spent.

**On any doubt the answer is no.** A store that raises shuts the door, a ledger that cannot answer counts as
the cap reached, an author nobody marked may not call the persona. What an application may legitimately want
to answer the other way has a named option, off unless it is asked for:

* a cap of zero or below means «no limit»: ``non_positive_cap_is_unlimited`` (:func:`room_spend_allows`);
* an author with no marks may call any persona: ``unmarked_reaches_any``, and a room with no persona of its own
  may be called: ``room_without_persona_is_open`` (:func:`author_marks_allow`);
* a door that trusts what it read for a while: ``cache_s`` and ``recheck_s`` (:class:`GroupDoor`).

**A turn says whether somebody called it.** :class:`GroupTurn` carries ``mode``, and ``called_mode``, the
application's word for a turn a member asked for. Any other turn, one that does not say included, is
SPONTANEOUS (:func:`is_spontaneous`): the room is shut to writes for it, and it stops at its own share of the
room's cap (:func:`spend_share`), so that the rest is there for whoever calls.

**The cap and two turns at once.** The room's spend is read before a turn and written after it, so two turns
that ran together would both pass the same reading. Run every turn of a room under :func:`room_lock_key`, and
the room goes over its cap by one turn at most.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field, replace
from typing import Any, Awaitable, Callable, Iterable, Optional, Union

from cogno_gateway.groups.registry import (_DOORS, SERVED_TRIGGERS, Group, GroupStore, _id, _named,
                                           _number)

__all__ = [
    "GroupDoor",
    "GroupTurn",
    "author_marks_allow",
    "engage_session_id",
    "is_admin_class",
    "is_spontaneous",
    "reply_may_call",
    "room_is_open",
    "room_lock_key",
    "room_spend_allows",
    "spend_share",
    "triggered",
]

logger = logging.getLogger(__name__)

#: How many times one question reads the store when the tenant's rooms keep being written meanwhile.
_READS_PER_QUESTION = 3


# ── the room, and the message ─────────────────────────────────────────────────────────────────

def room_is_open(group: "Optional[Group]") -> bool:
    """Registered, opened by the operator, with a daily cap somebody filled in and a trigger this library
    serves (:data:`~cogno_gateway.groups.registry.SERVED_TRIGGERS`)."""
    return bool(group is not None and group.enabled is True and group.daily_budget_set is True
                and group.trigger in SERVED_TRIGGERS)


def _mentions(group: Any, msg: Any) -> bool:
    """The channel said the text mentions the bot (Telegram knows its own handle), or the bot's own id in the
    room is one of the ids the message mentions (WhatsApp). No id kept for the room: the second never fires."""
    if getattr(msg, "mentions_bot", False) is True:
        return True
    lid = getattr(group, "bot_lid", "")
    ids = getattr(msg, "mentioned_ids", ())
    return _named(lid) and isinstance(ids, (tuple, list, set, frozenset)) and lid in ids


def triggered(group: Group, msg: Any) -> bool:
    """Does this message call the bot, under the room's trigger? A trigger this library does not serve is
    never pulled, and a message another BOT wrote calls nobody (``author_is_bot``, unless it is absent or the
    literal ``False``): two bots that answer each other never stop."""
    if getattr(msg, "author_is_bot", False) is not False:
        return False
    if group.trigger == "mention":
        return _mentions(group, msg)
    if group.trigger == "mention_or_reply":
        return _mentions(group, msg) or getattr(msg, "reply_to_bot", False) is True
    return False


def reply_may_call(group: Group, msg: Any) -> bool:
    """Could a REPLY be the only thing that calls the bot here? Only then is it worth looking up whether the
    quoted message is one of the bot's: under ``mention`` a reply never calls it, and a message the channel
    already marked as a mention needs no second reason."""
    return group.trigger == "mention_or_reply" and getattr(msg, "mentions_bot", False) is not True


# ── the author, and the persona ───────────────────────────────────────────────────────────────

def _marks(values: Any) -> "Optional[set[str]]":
    """Persona ids folded the way they are compared, or ``None`` when they cannot be read: text in the place of
    a list is one id or many, and nobody can tell."""
    if isinstance(values, str):
        return None
    try:
        return {str(v).strip().upper() for v in values if str(v).strip()}
    except TypeError:
        return None


def author_marks_allow(identity: Any, persona_id: str, *, unmarked_reaches_any: bool = False,
                       room_without_persona_is_open: bool = False) -> bool:
    """May this author talk to ``persona_id`` by their OWN marks (``identity.allowed_personas``)?

    It needs nothing but the identity, so it can be asked before anything of the room is read. It is one half
    of the question: whether the tenant, its plan and its settings let the persona answer is the
    application's to ask before the turn. Nobody (``None``) and marks that cannot be read are always ``False``.

    ``unmarked_reaches_any=True`` reads an author with no marks as one with no restriction. It is unsafe
    where marks are filled in by hand: whoever was forgotten may call every persona.
    ``room_without_persona_is_open=True`` answers yes for a room with no persona of its own, which is only
    right when a later check settles who answers there. Each is on only with the literal ``True``."""
    if identity is None:
        return False
    target = str(persona_id or "").strip().upper()
    if not target:
        return room_without_persona_is_open is True
    kept = getattr(identity, "allowed_personas", None)
    marks = set() if kept is None else _marks(kept)
    if marks is None:
        return False
    return target in marks if marks else unmarked_reaches_any is True


_ABSENT = object()
#: Values that are no catalogue entry: whoever passed one has nothing to say about the persona.
_NO_ENTRY = (str, bytes, int, float, list, tuple, set, frozenset)


def _admin_only(spec: Any) -> bool:
    """``admin_only`` of a catalogue entry: an object's attribute, or the key of a mapping or of a driver's row.
    Not there is no; anything but the literal ``False`` is yes, and so is an entry that cannot be read."""
    try:
        said = getattr(spec, "admin_only", _ABSENT)
        if said is _ABSENT and hasattr(spec, "keys"):
            said = spec["admin_only"] if "admin_only" in spec.keys() else False
    except Exception:  # noqa: BLE001 — a rule nobody can read is the stricter one
        return True
    return isinstance(spec, _NO_ENTRY) if said is _ABSENT else said is not False


def is_admin_class(persona_id: str, spec: Any = None, *, admin_personas: "Iterable[str]") -> bool:
    """Is this persona one no room may run? By its own catalogue entry, an object or a mapping, whose
    ``admin_only`` leaves it out only when it is absent or the literal ``False``, or by its id, in
    ``admin_personas`` whatever its case. An entry or an ``admin_personas`` that cannot be read makes the
    persona one of them."""
    if spec is not None and _admin_only(spec):
        return True
    ids = _marks(admin_personas)
    return ids is None or str(persona_id or "").strip().upper() in ids


# ── the door ──────────────────────────────────────────────────────────────────────────────────

def _seconds(value: Any) -> float:
    number = _number(value)
    if number is None or number < 0:
        raise ValueError("a door's cache time is a number of seconds, zero or more")
    return number


class GroupDoor:
    """The rooms that are open, read through the store. A store that raises, or a switch that cannot be read,
    shuts the door.

    ``flag`` is the deployment's switch for group chats, already read, or a function that reads it, asked at
    every message; only the literal ``True`` opens anything.

    ``cache_s`` is how long what was read of a tenant is trusted. It is zero, a read per message, because the
    price of a longer one is that a room closed in ANOTHER process goes on answering until it runs out; in
    this one, :func:`~cogno_gateway.groups.registry.invalidate_doors` closes it at once. ``recheck_s`` is how
    soon a room NOT open in what is held is read again, so that a room somebody has just opened does not wait
    for the whole cache."""

    def __init__(self, store: "Optional[GroupStore]", *, flag: "Union[bool, Callable[[], bool]]",
                 cache_s: float = 0.0, recheck_s: float = 0.0,
                 clock: "Callable[[], float]" = time.monotonic) -> None:
        self._store = store
        self._flag = flag
        self._cache_s = _seconds(cache_s)
        self._recheck_s = _seconds(recheck_s)
        self._clock = clock
        self._cache: "dict[str, tuple[float, dict[str, Group]]]" = {}
        self._forgotten: "dict[str, int]" = {}
        _DOORS.add(self)

    def invalidate(self, tenant_id: str) -> None:
        """Forget what this door read of ``tenant_id``, a read still on its way included: the next message
        reads the store."""
        tenant_id = _id(tenant_id)
        self._forgotten[tenant_id] = self._forgotten.get(tenant_id, 0) + 1
        self._cache.pop(tenant_id, None)

    def known(self, tenant_id: str, room: str) -> bool:
        """Is ``room``, open or not, in what this door HOLDS of the tenant? Never reads the store: a tenant not
        read yet, or read too long ago, is ``False``."""
        hit = self._held(_id(tenant_id), self._clock())
        return hit is not None and _id(room) in hit[1]

    async def known_fresh(self, tenant_id: str, room: str) -> "Optional[bool]":
        """Is ``room`` one of the tenant's? :meth:`known`, on what is read now when nothing recent is held.
        ``None`` when the store cannot be read, and then nothing should be registered blind."""
        tenant_id, now = _id(tenant_id), self._clock()
        hit = self._held(tenant_id, now) or await self._read(tenant_id, now)
        return None if hit is None else _id(room) in hit[1]

    async def room(self, tenant_id: str, room: str) -> "Optional[Group]":
        """The room's row when the door is OPEN for it (:func:`room_is_open`), else ``None``."""
        tenant_id, room = _id(tenant_id), _id(room)
        if not self._switched_on() or not _named(tenant_id) or not _named(room):
            return None
        now = self._clock()
        held = self._held(tenant_id, now)
        hit = held or await self._read(tenant_id, now)
        if hit is None:
            return None
        group = hit[1].get(room)
        if held is not None and not room_is_open(group) and now - held[0] >= self._recheck_s:
            hit = await self._read(tenant_id, now)
            if hit is None:
                return None
            group = hit[1].get(room)
        return group if room_is_open(group) else None

    def _switched_on(self) -> bool:
        if not callable(self._flag):
            return self._flag is True
        try:
            return self._flag() is True
        except Exception as exc:  # noqa: BLE001 — a switch nobody can read is off
            logger.warning("event=group_door_flag_failed error=%s", type(exc).__name__)
            return False

    def _held(self, tenant_id: str, now: float) -> "Optional[tuple[float, dict[str, Group]]]":
        hit = self._cache.get(tenant_id)
        return None if hit is None or now - hit[0] >= self._cache_s else hit

    async def _read(self, tenant_id: str, now: float) -> "Optional[tuple[float, dict[str, Group]]]":
        """The tenant's rooms, read and held; ``None`` when they cannot be read. A read that crosses an
        :meth:`invalidate` may carry the row as it was BEFORE the write, so it is made again and never held.
        When the tenant's rooms are written at every one of the reads, the last is the answer to this question
        alone: many rooms registered at once must not silence one that is open. A row of another tenant is
        nobody's room here."""
        if self._store is None:
            return None
        rooms: "dict[str, Group]" = {}
        for _ in range(_READS_PER_QUESTION):
            before = self._forgotten.get(tenant_id, 0)
            try:
                rooms = {g.group_id: g for g in await self._store.list_groups(tenant_id)
                         if g.tenant_id == tenant_id}
            except Exception as exc:  # noqa: BLE001 — a door that cannot read is shut
                logger.warning("event=group_door_store_failed error=%s", type(exc).__name__)
                return None
            if self._forgotten.get(tenant_id, 0) == before:
                hit = (now, rooms)
                self._cache[tenant_id] = hit
                return hit
        return now, rooms


# ── the room's money ──────────────────────────────────────────────────────────────────────────

def _over(reason: str) -> bool:
    logger.warning("event=group_budget_unreadable reason=%s", reason)
    return False


async def room_spend_allows(reader: "Optional[Callable[..., Awaitable[Any]]]", group: Group, *,
                            session_prefix: str, share: float = 1.0,
                            non_positive_cap_is_unlimited: bool = False) -> bool:
    """Is the room under its daily cap (``group.daily_budget_brl``)?

    ``reader(tenant_id=, session_prefix=)`` answers what the room's sessions spent over the last day, in the
    currency of the cap. ``share`` is the fraction of the cap this turn may see spent, above zero and up to
    one (:func:`spend_share`): a spontaneous turn stops once the ROOM's spend, whoever caused it, reaches it.

    Whatever cannot be answered counts as the cap reached: a cap nobody filled in, no reader, a reader that
    raises or answers something that is not an amount, a cap or a share that is not a number, a turn that does
    not name its tenant and the prefix its sessions share.

    ``non_positive_cap_is_unlimited=True`` lets every turn through when the cap is zero or below, for an
    application whose operators write ``0`` for «no limit». It is unsafe otherwise: a number that went
    wrong on its way to the row leaves the room with no limit and the ledger unread."""
    if group.daily_budget_set is not True:
        return False
    cap = _number(group.daily_budget_brl)
    if cap is None:
        return _over("cap_not_a_number")
    if cap <= 0:
        return True if non_positive_cap_is_unlimited is True else _over("cap_not_positive")
    fraction = _number(share)
    if fraction is None or not 0 < fraction <= 1:
        return _over("share_not_a_fraction")
    if not _named(group.tenant_id) or not _named(session_prefix):
        return _over("no_scope")
    if reader is None:
        return _over("no_reader")
    try:
        spent = _number(await reader(tenant_id=group.tenant_id, session_prefix=session_prefix))
    except Exception as exc:  # noqa: BLE001 — a ledger that cannot answer counts as the cap reached
        logger.warning("event=group_budget_unreadable reason=reader_failed error=%s", type(exc).__name__)
        return False
    if spent is None or spent < 0:
        return _over("spend_not_an_amount")
    return spent < cap * fraction


# ── the turn ──────────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class GroupTurn:
    """What a turn needs to know about running in a room. Hand it on as THIS object and recognise it by its
    type: whatever comes from outside carries text and never an instance, so no request can claim to be a
    turn of a room.

    Two turns are equal when their room, persona and session prefix are. Out of the ``repr``: the room's id,
    the prefix, the lines and the member's label."""

    room: str = field(repr=False)
    persona_id: str
    #: What every session of the room starts with: the cap is summed over it.
    session_prefix: str = field(repr=False)
    group: Group = field(compare=False)
    #: The room's recent lines before the calling message, and the label of the member being answered.
    room_lines: "tuple[Any, ...]" = field(default=(), compare=False, repr=False)
    author_label: str = field(default="", compare=False, repr=False)
    #: What kind of turn this is, in the application's words, and the word of those that means a member CALLED
    #: the bot. A turn that does not say both is one nobody called.
    mode: str = field(default="", compare=False)
    #: The room's older conversation, oldest first.
    history: "tuple[Any, ...]" = field(default=(), compare=False, repr=False)
    called_mode: str = field(default="", compare=False, repr=False)

    def __post_init__(self) -> None:
        """A turn nobody called is READ-ONLY, whatever the room allows and whoever wrote: its copy of the room
        is shut to writes here, where the turn is made."""
        if is_spontaneous(self) and self.group.write_enabled is not False:
            object.__setattr__(self, "group", replace(self.group, write_enabled=False))


def is_spontaneous(turn: "Optional[GroupTurn]") -> bool:
    """Is this a room's turn that NOBODY called? ``None``, a turn outside a room, is not."""
    if turn is None:
        return False
    return not (_named(turn.called_mode) and turn.mode == turn.called_mode)


def spend_share(turn: "Optional[GroupTurn]", *, spontaneous_share: float) -> float:
    """The fraction of the room's cap this turn may see spent, for :func:`room_spend_allows`: all of it when a
    member called, ``spontaneous_share`` when nobody did. No turn, or a share that is not a fraction, is
    ``0.0``, which nothing passes."""
    if turn is None:
        return 0.0
    if not is_spontaneous(turn):
        return 1.0
    fraction = _number(spontaneous_share)
    return fraction if fraction is not None and 0 < fraction <= 1 else 0.0


def engage_session_id(session_prefix: str, author_id: str) -> str:
    """The session of a spontaneous turn: the room's prefix, so that the room's cap counts it; a segment of its
    own, so that it never touches what the member's own session in the room holds; and who wrote, at the end,
    so that erasing the person takes it. Raises ``ValueError`` without a prefix or an author, whose session
    would be shared by everybody."""
    author_id = _id(author_id)
    if not _named(session_prefix) or not _named(author_id):
        raise ValueError("a spontaneous session needs the room's prefix and an author")
    return f"{session_prefix}engage:{author_id}"


def room_lock_key(turn: GroupTurn) -> str:
    """The lock a turn holds for its WHOLE run, one per room (module docstring). Its namespace is its own, so it
    is never also a session id."""
    return f"grouproom:{turn.session_prefix}"
