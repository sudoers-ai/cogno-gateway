"""
cogno_gateway.groups.registry — the rooms a tenant has, and how a room gets on that list: CLOSED.

A :class:`Group` is one row: an opaque provider ``group_id``, a display ``name`` and the room's policy.
Every policy field defaults to the value that does the least, so a row somebody forgot to fill in is a
room that answers nobody. :class:`GroupStore` is the contract, :class:`InMemoryGroupStore` its double for
development and tests.

**A room registers itself, and never opens itself.** :func:`record_membership` writes the row when the
bot is put in a room (Telegram says so with a ``MEMBERSHIP`` message) and :func:`record_room_from_message`
when a room is first heard from (WhatsApp says nothing when a bot is added). Both write a room that is not
enabled, has no persona and no daily cap, so it stays silent until an operator opens it. A room the bot
leaves is closed, and stays closed when the bot comes back.

**What is asked beside the registration**, once, never on a turn: whether a Telegram bot can hear the room
at all (:func:`read_bot_privacy`), and which of the participants of a WhatsApp room is the bot itself
(:func:`read_bot_lid`), because a WhatsApp mention names the bot by an id only the room's own list knows.
An answer that is missing, late or ambiguous is said as such and never guessed.

The library reads no environment variable: ``flag`` is the switch, already read by the caller, and only
the literal ``True`` is on.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
import unicodedata
import weakref
from dataclasses import dataclass, field, replace
from decimal import Decimal
from itertools import islice
from numbers import Real
from typing import Any, Awaitable, Callable, Mapping, Optional, Protocol, runtime_checkable
from uuid import UUID

from cogno_gateway.ingress.ids import AmbiguousId, normalize_whatsapp_id

__all__ = [
    "BOT_LEFT",
    "BOT_LID_OUTCOMES",
    "BOT_LID_READ_S",
    "BOT_PRESENCE_VALUES",
    "BOT_PRESENT",
    "BOT_PRIVACY_OFF",
    "BOT_PRIVACY_ON",
    "BOT_PRIVACY_UNKNOWN",
    "BotLidRead",
    "GROUP_TOGGLE_VALUES",
    "GROUP_TRIGGERS",
    "Group",
    "GroupStore",
    "InMemoryGroupStore",
    "MAX_ROOM_MEMBERS",
    "MEMBERSHIP_OUTCOMES",
    "POLICY_FIELDS",
    "PRIVACY_READ_S",
    "ROOM_REGISTER_OUTCOMES",
    "SERVED_TRIGGERS",
    "TALK_ANY_SUBJECT",
    "TALK_MODE_VALUES",
    "TALK_SUBJECT_ONLY",
    "bot_privacy",
    "group_name_problem",
    "invalidate_doors",
    "pick_bot_lid",
    "privacy_on_flag",
    "read_bot_lid",
    "read_bot_lid_and_subject",
    "read_bot_privacy",
    "record_membership",
    "record_room_from_message",
    "strip_device_suffix",
    "wa_number_forms",
    "wa_same_number",
]

logger = logging.getLogger(__name__)

#: When a member's message may call the bot: ``mention`` (the text @-mentions it), ``mention_or_reply``
#: (that, or a reply to one of the bot's own messages), ``keyword`` and ``all``.
GROUP_TRIGGERS = ("mention", "mention_or_reply", "keyword", "all")

#: The triggers the door serves. ``keyword`` and ``all`` are part of the vocabulary and open nothing: a room
#: on either stays shut, since a bot that answers every line multiplies what the room costs.
SERVED_TRIGGERS = ("mention", "mention_or_reply")

#: ``Group.bot_presence``: where the bot is, as its last membership event said. ``""`` is a row no event
#: has spoken for.
BOT_PRESENT = "present"
BOT_LEFT = "left"
BOT_PRESENCE_VALUES = ("", BOT_PRESENT, BOT_LEFT)

#: ``Group.talk_mode``: the persona's own subject only, or any subject. A reader compares with
#: :data:`TALK_ANY_SUBJECT` for equality, so a value outside this tuple opens nothing.
TALK_SUBJECT_ONLY = ""
TALK_ANY_SUBJECT = "any_subject"
TALK_MODE_VALUES: "tuple[str, ...]" = (TALK_SUBJECT_ONLY, TALK_ANY_SUBJECT)

#: What a per-room override of a company switch (``offtopic_mute``, ``mentions``) may hold: ``""`` follows
#: the company, ``"on"`` and ``"off"`` decide for this room.
GROUP_TOGGLE_VALUES: "tuple[str, ...]" = ("", "on", "off")

#: A list of participants longer than this is not a room's list: it is an answer nobody could read.
MAX_ROOM_MEMBERS = 10_000


def _id(value: Any) -> str:
    """An id as the TEXT every row and cache here is keyed by. A provider or a driver may hand the same one over
    as a number, and a room closed under ``"7"`` must not go on answering under ``7``. What is no id is ``""``."""
    if isinstance(value, str):
        return value
    return str(value) if isinstance(value, (int, UUID)) and not isinstance(value, bool) else ""


@dataclass(frozen=True)
class Group:
    """One room of one tenant, and its policy. The defaults are the ones that do the least: a row read
    without a field is a room that does not do what that field allows.

    Out of the ``repr``: the room's id, its name, its scope, the bot's id in it and the webhook key, which
    belong to the customer or to the wiring, so that a logged or failing :class:`Group` shows none.

    Both ids are text, whatever they came as, and ``""`` when they were no id."""

    tenant_id: str
    group_id: str = field(repr=False)
    name: str = field(default="", repr=False)
    #: The operator opened the room. Only the literal ``True`` opens it (:func:`~cogno_gateway.groups.door.room_is_open`).
    enabled: bool = False
    #: Who answers in the room; ``""`` is nobody chosen yet.
    persona_id: str = ""
    trigger: str = "mention_or_reply"
    #: The room's cap over a rolling day, in the currency the ledger's reader answers in, and whether
    #: somebody FILLED IT IN: a cap nobody filled in keeps the room shut.
    daily_budget_brl: float = 0.0
    daily_budget_set: bool = False
    allowed_bots: "tuple[str, ...]" = ()
    bot_presence: str = ""
    bot_presence_at: float = 0.0
    #: The channel the room lives on, which is where a notice to it goes out.
    provider: str = "telegram"
    #: The bot's OWN id in this WhatsApp room (:func:`read_bot_lid`). A WhatsApp mention names the bot by it,
    #: so while it is ``""`` no mention calls the bot there.
    bot_lid: str = field(default="", repr=False)
    #: The webhook key the room's first message arrived on, for a tenant with more than one number: a
    #: notice to the room goes out over the same one. ``""`` falls back to ``provider``.
    channel_key: str = field(default="", repr=False)
    #: The operator opened the room to WRITES asked for by the team.
    write_enabled: bool = False
    #: This room's override of two company switches (:data:`GROUP_TOGGLE_VALUES`): the pause after an
    #: off-topic run, and the @-mention of whoever asked.
    offtopic_mute: str = ""
    mentions: str = ""
    #: :data:`TALK_MODE_VALUES`.
    talk_mode: str = ""
    #: What the room is ABOUT, as sorted ``(key, value)`` pairs the application gives a meaning to.
    room_scope: "tuple[tuple[str, str], ...]" = field(default=(), repr=False)
    #: The room's messages are kept in the application's long store.
    keep_history: bool = False
    #: The agent may speak in the room without being called.
    chatty: bool = False
    #: The agent may learn from what registered members write in the room.
    learn: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "tenant_id", _id(self.tenant_id))
        object.__setattr__(self, "group_id", _id(self.group_id))


#: The fields an operator's edit may write, and nothing else: a store builds its UPDATE from THIS tuple,
#: never from the keys of a request. ``bot_lid`` is not here on purpose: it is read from the room's own
#: participants (:meth:`GroupStore.record_bot_lid`), and one typed by hand would be invented.
POLICY_FIELDS: "tuple[str, ...]" = (
    "enabled", "persona_id", "trigger", "daily_budget_brl", "daily_budget_set", "name",
    "write_enabled", "offtopic_mute", "mentions", "talk_mode", "room_scope", "keep_history", "chatty",
    "learn")


@runtime_checkable
class GroupStore(Protocol):
    """The rooms of each tenant. Async: a real adapter does I/O."""

    async def list_groups(self, tenant_id: str) -> "list[Group]":
        """Every room of the tenant, policy included."""
        ...

    async def upsert(self, group: Group) -> None:
        """Register a room, with its name, ``provider`` and ``channel_key``, or rename one. A room that exists
        keeps its policy, so renaming never opens it, and its key. It keeps its ``provider`` too, and one that
        differs raises ``ValueError`` and writes nothing: rename a room from the row :meth:`list_groups` gave."""
        ...

    async def delete(self, tenant_id: str, group_id: str) -> bool:
        """Forget the room; ``False`` when there was none."""
        ...

    async def update_policy(self, tenant_id: str, group_id: str,
                            fields: "Mapping[str, Any]") -> "Optional[Group]":
        """Write the :data:`POLICY_FIELDS` among ``fields``; ``None`` when the room is not registered."""
        ...

    async def record_presence(self, tenant_id: str, group_id: str, *, present: bool, name: str, at: float,
                              provider: str = "telegram", channel_key: str = "") -> "Optional[Group]":
        """The bot is in the room, or left it (:func:`record_membership`)."""
        ...

    async def record_bot_lid(self, tenant_id: str, group_id: str, lid: str) -> "Optional[Group]":
        """The bot's own id in the room, ``""`` included: a read that failed clears the old one."""
        ...

    async def record_name_if_empty(self, tenant_id: str, group_id: str, name: str) -> "Optional[Group]":
        """Name a room that has no name, in one guarded write; ``None`` when nothing was written."""
        ...


def _named(value: Any) -> bool:
    """Is this an id at all? A blank one, or one that is not text, names nothing."""
    return isinstance(value, str) and bool(value.strip())


def _number(value: Any) -> "Optional[float]":
    """``value`` as a finite number, or ``None``. A boolean, text, an infinity, a NaN and a whole number too
    large to compare are not numbers anybody meant."""
    if isinstance(value, bool) or not isinstance(value, (Real, Decimal)):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    return number if math.isfinite(number) else None


def group_name_problem(raw: Any, *, max_chars: int) -> "Optional[str]":
    """Why ``raw`` cannot be KEPT as a room's name, or ``None``: ``group_name_empty`` (a blank room cannot
    be addressed), ``group_name_too_long`` (over ``max_chars``, once trimmed) or ``group_name_invalid`` (more
    than one line, or a control or format character: invisible on a screen, alive in a prompt).

    Refused, never trimmed of content, and the name is never in the answer. A ``max_chars`` that is not a
    whole number above zero lets no name through. That two rooms of a tenant do not share a name is asked
    where the tenant's list is (:func:`~cogno_gateway.groups.members.record_group_name_from_subject`)."""
    value = str(raw or "").strip()
    if not value:
        return "group_name_empty"
    if isinstance(max_chars, bool) or not isinstance(max_chars, int) or len(value) > max_chars:
        return "group_name_too_long"
    if value.splitlines() != [value]:
        return "group_name_invalid"
    if any(unicodedata.category(ch) in ("Cc", "Cf") for ch in value):
        return "group_name_invalid"
    return None


class InMemoryGroupStore:
    """The rooms of this process, for development and tests. A tenant or a room with no id is never kept.

    ``keep_history_at_birth=True`` makes a room registered from now on start with ``keep_history`` on. It is
    off because keeping what a room's members write is a decision about them, and nobody made it yet when a
    room registers itself."""

    def __init__(self, *, keep_history_at_birth: bool = False) -> None:
        self._by_key: "dict[tuple[str, str], Group]" = {}
        self._keep_history_at_birth = keep_history_at_birth is True

    def _keep(self, group: Group) -> "Optional[Group]":
        if not (_named(group.tenant_id) and _named(group.group_id)):
            return None
        self._by_key[(group.tenant_id, group.group_id)] = group
        return group

    async def list_groups(self, tenant_id: str) -> "list[Group]":
        return [g for (tenant, _room), g in self._by_key.items() if tenant == _id(tenant_id)]

    async def upsert(self, group: Group) -> None:
        prior = self._by_key.get((group.tenant_id, group.group_id))
        if prior is None:
            self._keep(Group(tenant_id=group.tenant_id, group_id=group.group_id, name=group.name,
                             provider=group.provider, channel_key=group.channel_key,
                             keep_history=self._keep_history_at_birth))
        elif group.provider != prior.provider:
            raise ValueError("the room is registered on another channel")
        else:
            self._keep(replace(prior, name=group.name))

    async def delete(self, tenant_id: str, group_id: str) -> bool:
        return self._by_key.pop((_id(tenant_id), _id(group_id)), None) is not None

    def put_policy(self, group: Group) -> None:
        """Write a row WHOLE, policy included: the way a test opens a room. Not part of the contract."""
        self._keep(group)

    async def update_policy(self, tenant_id: str, group_id: str,
                            fields: "Mapping[str, Any]") -> "Optional[Group]":
        prior = self._by_key.get((_id(tenant_id), _id(group_id)))
        if prior is None:
            return None
        return self._keep(replace(prior, **{k: v for k, v in fields.items() if k in POLICY_FIELDS}))

    async def record_presence(self, tenant_id: str, group_id: str, *, present: bool, name: str, at: float,
                              provider: str = "telegram", channel_key: str = "") -> "Optional[Group]":
        """Present: a room nobody knew is written closed; a known one keeps its policy, name, provider and
        key, and only its presence moves. Left: the room is closed, and one never registered stays so."""
        prior = self._by_key.get((_id(tenant_id), _id(group_id)))
        if not present:
            if prior is None:
                return None
            return self._keep(replace(prior, enabled=False, bot_presence=BOT_LEFT, bot_presence_at=at))
        if prior is None:
            return self._keep(Group(
                tenant_id=tenant_id, group_id=group_id, name=name, bot_presence=BOT_PRESENT,
                bot_presence_at=at, provider=provider, channel_key=channel_key,
                keep_history=self._keep_history_at_birth))
        return self._keep(replace(prior, bot_presence=BOT_PRESENT, bot_presence_at=at))

    async def record_bot_lid(self, tenant_id: str, group_id: str, lid: str) -> "Optional[Group]":
        prior = self._by_key.get((_id(tenant_id), _id(group_id)))
        return None if prior is None else self._keep(replace(prior, bot_lid=str(lid or "")))

    async def record_name_if_empty(self, tenant_id: str, group_id: str, name: str) -> "Optional[Group]":
        prior = self._by_key.get((_id(tenant_id), _id(group_id)))
        if prior is None or prior.name:
            return None
        return self._keep(replace(prior, name=str(name or "")))


# ── the doors that hold what they read of a store ─────────────────────────────────────────────

#: Every door of THIS process (:class:`~cogno_gateway.groups.door.GroupDoor` adds itself).
_DOORS: "weakref.WeakSet[Any]" = weakref.WeakSet()


def invalidate_doors(tenant_id: str) -> int:
    """Make every door of this process read ``tenant_id``'s rooms again, and say how many doors there are.
    Call it after a write to the store, so that a room somebody closed is quiet at the next message and
    not when a cache expires. It reaches this process only: a door in another one keeps what it holds
    until its own cache runs out."""
    doors = list(_DOORS)
    for door in doors:
        door.invalidate(tenant_id)
    return len(doors)


# ── a room registers itself ───────────────────────────────────────────────────────────────────

#: What :func:`record_membership` answers, a closed list.
MEMBERSHIP_OUTCOMES = ("registered", "present_again", "left", "left_unregistered", "switch_off",
                       "no_store", "no_tenant", "store_failed", "not_membership")


async def record_membership(store: "Optional[GroupStore]", tenant_id: str, msg: Any, *, flag: bool,
                            name_from_title: "Optional[Callable[[str], str]]" = None,
                            clock: "Callable[[], float]" = time.time) -> str:
    """Record THIS bot joining or leaving a room (a ``MEMBERSHIP`` message) and say what was done, one of
    :data:`MEMBERSHIP_OUTCOMES`. It is nobody's message, so nothing about it should reach a turn.

    Joining writes the row closed and changes nothing of a room already known; leaving closes the room and
    keeps the row. The doors of this process forget the tenant after a write. A store that raises is logged
    by class and the room stays as it was. With ``flag`` not ``True`` nothing is written.

    The room's TITLE is what whoever added the bot typed, and a stored name may reach a screen or a prompt.
    So it is not kept: the room is born with no name, and
    :func:`~cogno_gateway.groups.members.record_group_name_from_subject` can name it from the title after
    asking everything a name is asked. ``name_from_title`` stores what it makes of the title with none of
    those questions."""
    tenant_id = _id(tenant_id)
    membership = getattr(msg, "membership", None)
    status = getattr(membership, "status", None)
    room = str(getattr(msg, "conversation_id", "") or "")
    if status not in ("joined", "left") or not room:
        return "not_membership"
    if flag is not True:
        return "switch_off"
    if store is None or not hasattr(store, "record_presence"):
        return "no_store"
    if not _named(tenant_id):
        return "no_tenant"
    joined = status == "joined"
    title = getattr(membership, "title", "")
    try:
        # Only a birth has a use for the name, and a title that cannot be read must never keep a room the
        # bot left from being closed.
        name = name_from_title(title) if joined and name_from_title and isinstance(title, str) else ""
        before = {g.group_id for g in await store.list_groups(tenant_id)}
        after = await store.record_presence(tenant_id, room, present=joined, name=str(name or ""),
                                            at=float(clock()))
    except Exception as exc:  # noqa: BLE001 — best effort: the operator can still register it by hand
        logger.warning("event=group_membership_failed error=%s", type(exc).__name__)
        return "store_failed"
    invalidate_doors(tenant_id)
    if not joined:
        return "left" if after is not None else "left_unregistered"
    return "present_again" if room in before else "registered"


#: What :func:`record_room_from_message` answers, a closed list. ``known`` is the caller's own word for a
#: room its door already holds: the function never answers it.
ROOM_REGISTER_OUTCOMES = ("registered", "known", "switch_off", "no_store", "no_tenant", "not_whatsapp",
                          "store_failed")


async def record_room_from_message(store: "Optional[GroupStore]", tenant_id: str, msg: Any, *, flag: bool,
                                   channel_key: str = "",
                                   clock: "Callable[[], float]" = time.time) -> str:
    """Register a WhatsApp room the store does not know yet, from the first message heard in it, and say
    what was done, one of :data:`ROOM_REGISTER_OUTCOMES`.

    The row is written closed, with ``channel_key`` (the webhook key the message arrived on) and no name.
    Nothing of the message is read or kept but the room's id: no author and no text. Ask
    :meth:`~cogno_gateway.groups.door.GroupDoor.known_fresh` first, so that a room is written once, at its
    birth. A store that raises is logged by class, and the room stays unknown and silent."""
    tenant_id = _id(tenant_id)
    if flag is not True:
        return "switch_off"
    if store is None or not hasattr(store, "record_presence"):
        return "no_store"
    room = str(getattr(msg, "conversation_id", "") or "")
    if not room or str(getattr(msg, "channel", "") or "").strip().lower() != "whatsapp":
        return "not_whatsapp"
    if not _named(tenant_id):
        return "no_tenant"
    try:
        await store.record_presence(tenant_id, room, present=True, name="", at=float(clock()),
                                    provider="whatsapp", channel_key=channel_key)
    except Exception as exc:  # noqa: BLE001 — best effort: the room stays unknown and silent
        logger.warning("event=group_room_register_failed error=%s", type(exc).__name__)
        return "store_failed"
    invalidate_doors(tenant_id)
    return "registered"


# ── one question to a provider, with an end ───────────────────────────────────────────────────

#: How long a read beside a registration may take, in seconds: the same budget the adapters' own
#: ``group_info`` gives itself.
PRIVACY_READ_S = 3.0
BOT_LID_READ_S = PRIVACY_READ_S


async def _answer_within(probe: "Callable[[], Awaitable[Any]]", timeout: float) -> "tuple[str, Any]":
    """``("ok", answer)``, ``("read_failed", None)`` or ``("timeout", None)``. The wait is on a task and never
    ``wait_for``: a probe that swallows the cancel must not hold whoever asked. A ``timeout`` that is not a
    number would be a wait with no end, so nothing is asked."""
    limit = _number(timeout)
    if limit is None:
        return "timeout", None

    async def _asked() -> "tuple[str, Any]":
        try:
            return "ok", await probe()
        except Exception:  # noqa: BLE001 — a probe that breaks, now or late, is a failed read and no text
            return "read_failed", None

    task = asyncio.ensure_future(_asked())
    try:
        done, _ = await asyncio.wait({task}, timeout=limit)
    finally:
        if not task.done():
            task.cancel()                # late, or whoever asked is gone: do not leave the question running
    if task not in done:
        return "timeout", None
    return ("read_failed", None) if task.cancelled() else task.result()


# ── can a Telegram bot hear the room ──────────────────────────────────────────────────────────

#: A Telegram bot's privacy mode, as ``getMe.can_read_all_group_messages`` says it. With privacy ON (the
#: field ``false``) Telegram delivers only commands addressed to the bot, replies to its own messages and
#: service messages: a mention alone never arrives. ``unknown`` is nobody could ask, and is never said as on.
BOT_PRIVACY_ON = "on"
BOT_PRIVACY_OFF = "off"
BOT_PRIVACY_UNKNOWN = "unknown"


def privacy_on_flag(state: str) -> "Optional[bool]":
    """The state as a boolean for a screen, ``None`` for unknown: never a guessed one."""
    if state == BOT_PRIVACY_ON:
        return True
    if state == BOT_PRIVACY_OFF:
        return False
    return None


def bot_privacy(reads_all: "Optional[bool]") -> str:
    """``can_read_all_group_messages`` as one of the three states: ``False`` is privacy on, ``True`` is off,
    and anything else is unknown."""
    if reads_all is False:
        return BOT_PRIVACY_ON
    if reads_all is True:
        return BOT_PRIVACY_OFF
    return BOT_PRIVACY_UNKNOWN


async def read_bot_privacy(probe: "Optional[Callable[[], Awaitable[Any]]]", *,
                           timeout: float = PRIVACY_READ_S) -> str:
    """Ask ``probe`` (an async read of ``can_read_all_group_messages``) and answer :func:`bot_privacy` of it.
    No probe, an exception or no answer within ``timeout`` is unknown."""
    if probe is None:
        return BOT_PRIVACY_UNKNOWN
    said, answer = await _answer_within(probe, timeout)
    return bot_privacy(answer) if said == "ok" else BOT_PRIVACY_UNKNOWN


# ── the ids of WhatsApp ───────────────────────────────────────────────────────────────────────

_DEVICE_SUFFIX = re.compile(r":\d+(?=@|$)")
#: A phone and its linked device as a list may give them: with no address around, or with a host where the
#: key's reader looks for no device (``@c.us``). Three digits at most: a longer one is a second number.
_LOOSE_DEVICE = re.compile(r"\A(\+?\d+):\d{1,3}(?=@|\Z)")
#: A Brazilian mobile with the ninth digit (country, area, ``9``, eight digits) and without it. Both reach
#: the same line, and a provider may name one person either way.
_BR_WITH_NINE = re.compile(r"^(55\d{2})9(\d{8})$")
_BR_WITHOUT_NINE = re.compile(r"^(55\d{2})(\d{8})$")


def strip_device_suffix(jid: str) -> str:
    """A WhatsApp id without its ``:<n>`` device part, which is about the phone in use and not the person."""
    return _DEVICE_SUFFIX.sub("", str(jid or ""))


def _wa_phone_digits(value: str) -> str:
    """An id as the key of a conversation reads it (:func:`~cogno_gateway.ingress.ids.normalize_whatsapp_id`):
    the digits of a phone, and what is not a phone in its own form. A text that reader refuses raises nothing in
    a room's door: it is itself in lower case, equal to that same text and never a number.

    The key does not guess that ``<number>:12`` is a number and its device. A room does: it is a tolerance, as
    the ninth digit is."""
    text = _LOOSE_DEVICE.sub(r"\1", str(value or "").strip())
    try:
        return normalize_whatsapp_id(text)
    except AmbiguousId:
        return text.lower()


def _forms(digits: str) -> "set[str]":
    forms = {digits}
    with_nine, without = _BR_WITH_NINE.match(digits), _BR_WITHOUT_NINE.match(digits)
    if with_nine:
        forms.add(with_nine.group(1) + with_nine.group(2))
    if without:
        forms.add(without.group(1) + "9" + without.group(2))
    return forms


def wa_number_forms(value: str) -> "tuple[str, ...]":
    """The ids one WhatsApp number may be stored under: its digits as they came, then the same Brazilian
    number with or without the ninth digit. An id that is not a phone is only itself.

    The ninth digit is forgiven in a room only: in the key of a conversation it would join two conversations."""
    digits = _wa_phone_digits(value)
    return (digits, *sorted(_forms(digits) - {digits})) if digits.isdigit() else (digits,)


def wa_same_number(a: str, b: str) -> bool:
    """Do two ids name the same WhatsApp number, with or without the Brazilian ninth digit? An id that is not
    a phone matches only itself, and a blank one matches nothing.

    It is for not counting, greeting or listing one person twice. It is not proof of who somebody is: a
    landline and a mobile of the same area can differ by exactly that digit.

    So the digit is forgiven in a room only, and the key of a conversation (``ingress.ids``) keeps it."""
    one, other = _wa_phone_digits(a), _wa_phone_digits(b)
    if not one or not other:
        return False
    if one == other:
        return True
    return one.isdigit() and other.isdigit() and bool(_forms(one) & _forms(other))


# ── the bot's own id in a WhatsApp room ───────────────────────────────────────────────────────

#: What :func:`read_bot_lid` answers, a closed list. ``found``: one owner and one member with its number.
#: ``no_owner_match``: no owner, or no member with its number. ``ambiguous``: more than one of either.
#: ``empty``: the room listed nobody. ``read_failed``, ``timeout``, ``no_channel``: there was no answer, not in
#: time, or nobody to ask. Only ``found`` carries an id.
BOT_LID_OUTCOMES = ("found", "no_owner_match", "ambiguous", "empty", "read_failed", "timeout",
                    "no_channel")


@dataclass(frozen=True)
class BotLidRead:
    """The bot's own id in a room (``""`` unless ``outcome`` is ``found``) and two counts: the members seen and
    how many had the owner's number. The counts may be logged; the id is out of the ``repr``."""

    bot_lid: str = field(repr=False)
    outcome: str
    items: int
    matches: int


def _owners_and_members(answer: Any) -> "tuple[tuple[str, ...], tuple[tuple[str, str], ...]]":
    """``(owner ids, (member id, phone) pairs)`` out of a provider's answer. Raises on any other shape and on a
    list no room can have."""
    owner_jids, members = answer
    owners = tuple(str(o) for o in islice(owner_jids, MAX_ROOM_MEMBERS + 1))
    pairs = tuple((str(mid), str(phone)) for (mid, phone) in islice(members, MAX_ROOM_MEMBERS + 1))
    if len(pairs) > MAX_ROOM_MEMBERS or len(owners) > MAX_ROOM_MEMBERS:
        raise ValueError("more participants than a room can have")
    return owners, pairs


def pick_bot_lid(owner_jids: "tuple[str, ...]", members: "tuple[tuple[str, str], ...]", *,
                 same: "Callable[[str, str], bool]") -> BotLidRead:
    """The bot's own id is the id of the ONE member whose phone is the connected instance's own: exactly one,
    or nothing, and never the first of several.

    ``owner_jids`` are the instance's candidates, ``members`` the room's ``(id, phone)`` pairs, and ``same`` is
    the application's rule for two numbers being one, which counts only when it answers ``True``. An entry
    with no id still counts as one of several."""
    items = len(members)
    if items == 0:
        return BotLidRead("", "empty", 0, 0)
    if len(owner_jids) != 1 or not owner_jids[0]:
        return BotLidRead("", "ambiguous" if len(owner_jids) > 1 else "no_owner_match", items, 0)
    owner = strip_device_suffix(owner_jids[0])
    matched = [mid for (mid, phone) in members if same(strip_device_suffix(phone), owner) is True]
    if len(matched) > 1:
        return BotLidRead("", "ambiguous", items, len(matched))
    if matched and matched[0]:
        return BotLidRead(matched[0], "found", items, 1)
    return BotLidRead("", "no_owner_match", items, len(matched))


async def read_bot_lid(probe: "Optional[Callable[[], Awaitable[Any]]]", *,
                       same: "Callable[[str, str], bool]",
                       timeout: float = BOT_LID_READ_S) -> BotLidRead:
    """Ask ``probe`` for ``(owner_jids, members)``, what ``EvolutionChannel.group_participants`` answers, and
    settle the bot's own id with :func:`pick_bot_lid`. Never raises: what went wrong is the outcome."""
    if probe is None:
        return BotLidRead("", "no_channel", 0, 0)
    said, answer = await _answer_within(probe, timeout)
    if said != "ok":
        return BotLidRead("", said, 0, 0)
    try:
        owners, members = _owners_and_members(answer)
        return pick_bot_lid(owners, members, same=same)
    except Exception:  # noqa: BLE001 — an answer nobody can read is a failed read
        return BotLidRead("", "read_failed", 0, 0)


async def read_bot_lid_and_subject(channel: Any, group_id: str, *, same: "Callable[[str, str], bool]",
                                   timeout: float = BOT_LID_READ_S) -> "tuple[BotLidRead, str]":
    """ONE read of a WhatsApp room: the bot's own id in it and the room's ``subject``, its name on WhatsApp.
    ``group_info`` answers both; a channel with only ``group_participants`` leaves the subject ``""``, and one
    with neither, or no channel, is ``no_channel``.

    The subject is text a member typed. It comes back so that the caller can ask of it what a name is asked
    (:func:`~cogno_gateway.groups.members.record_group_name_from_subject`), and it is never logged. It
    stands on its own: an ambiguous bot id does not take it away."""
    info = getattr(channel, "group_info", None)
    participants = getattr(channel, "group_participants", None)
    subject = [""]
    probe: "Optional[Callable[[], Awaitable[Any]]]" = None
    if info is not None:
        async def _info() -> Any:
            owners, members, said = await info(group_id)
            subject[0] = str(said or "")
            return owners, members
        probe = _info
    elif participants is not None:
        async def _participants() -> Any:
            return await participants(group_id)
        probe = _participants
    read = await read_bot_lid(probe, same=same, timeout=timeout)
    return read, subject[0]
