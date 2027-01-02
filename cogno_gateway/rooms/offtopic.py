"""
cogno_gateway.rooms.offtopic — pause whoever keeps leaving the subject, in a room or in private.

The buffer counts and keeps the pause (:meth:`~cogno_gateway.rooms.buffer.RoomBuffer.note_offtopic`);
this is the policy around it: is the pause on for this tenant and this room, does this person count, was
this turn off the subject, and what is said once when the pause begins.

**«Is this person paused?» has three answers** (:class:`MuteState`). A buffer that is down does not know,
and «not known» is neither yes nor no: a bot that reads it as «no» talks to somebody it had promised an
hour of silence. The caller decides, by comparing with a member; the state refuses to be used as a bool.

**On is a precedence, not a flag** (:func:`toggle_resolve`): an emergency shut-off, then the room's own
line, then the tenant's switch, then the deployment's list. Nothing here reads the environment or knows a
role's name: the host passes what it read and which roles are never paused.
"""

from __future__ import annotations

import enum
import logging
from dataclasses import dataclass
from typing import AbstractSet, Any, Callable, Literal, Optional, Tuple

from cogno_gateway.rooms._numbers import whole
from cogno_gateway.rooms.keys import id_text

__all__ = [
    "AFFIRMATIVE",
    "MuteState",
    "PauseTexts",
    "ToggleSource",
    "ToggleUnreadable",
    "company_toggle",
    "counts",
    "dm_mute_state",
    "is_offtopic",
    "mute_state",
    "note_and_pause_text",
    "note_dm_and_pause_text",
    "tenant_in_list",
    "toggle_decision",
    "toggle_resolve",
]

log = logging.getLogger(__name__)

#: The words that turn a list value on for EVERY tenant.
# The same words as `cogno_homeo.vocabulary.switches.ON`.
AFFIRMATIVE = frozenset({"1", "true", "yes", "on"})


# ── is it on? ─────────────────────────────────────────────────────────────────────────────────────

def tenant_in_list(tenant_id: str, raw: str, *, wildcard: bool = False) -> bool:
    """Is this tenant named by a tenant-LIST value? Blank names nobody; one of :data:`AFFIRMATIVE` alone
    (or, with ``wildcard=True``, a lone ``*``) names everybody; otherwise a comma-separated list of ids,
    compared exactly (an id is opaque: only the word that means everybody ignores case)."""
    token = str(raw or "").strip().lower()
    if not token:
        return False
    if token in AFFIRMATIVE or (wildcard is True and token == "*"):
        return True
    return str(tenant_id) in {part.strip() for part in str(raw).split(",") if part.strip()}


#: Which layer answered (:func:`toggle_resolve`). A tenant-level read (``group=""``) is never ``"room"``.
ToggleSource = Literal["off_emergency", "room", "company", "default"]


def toggle_resolve(*, emergency_off: bool, group: str, company: "Optional[bool]",
                   in_legacy_list: bool) -> "Tuple[bool, ToggleSource]":
    """Is a room's toggle ON, and which layer said so? In this order:

    1. ``emergency_off``: the deployment's shut-off wins. Anything but the literal ``False`` is off, so a
       shut-off nobody could read is one that holds;
    2. ``group``: the room's own line, ``"on"`` or ``"off"``; anything else inherits;
    3. ``company``: the tenant's switch when it HAS one (``None`` is absent). Only ``True`` is on;
    4. ``in_legacy_list``: the deployment's list (:func:`tenant_in_list`). Only ``True`` is on."""
    if emergency_off is not False:
        return False, "off_emergency"
    if group == "on":
        return True, "room"
    if group == "off":
        return False, "room"
    if company is not None:
        return company is True, "company"
    return in_legacy_list is True, "default"


def toggle_decision(*, emergency_off: bool, group: str, company: "Optional[bool]",
                    in_legacy_list: bool) -> bool:
    """The bool of :func:`toggle_resolve`, where the precedence lives."""
    return toggle_resolve(emergency_off=emergency_off, group=group, company=company,
                          in_legacy_list=in_legacy_list)[0]


class ToggleUnreadable(RuntimeError):
    """The tenant's switch could not be read, which is not the same as «the tenant has none»."""


async def company_toggle(tenants: Any, tenant_id: str, key: str, *,
                         unreadable_as_absent: bool = False) -> "Optional[bool]":
    """The tenant's own switch: ``key`` in the ``settings`` of ``await tenants.get(tenant_id)``. ``None``
    when there is no store, no such key, or a value that is not a bool: the tenant has no switch.

    A store that FAILS raises :class:`ToggleUnreadable` (with the failure's class and nothing else),
    because the tenant may have turned this off. ``unreadable_as_absent=True`` answers ``None`` instead,
    and the deployment's list then decides over a choice nobody could read."""
    if tenants is None:
        return None
    value, unread = None, ""
    try:
        settings = getattr(await tenants.get(id_text(tenant_id)), "settings", None) or {}
        value = settings.get(key)
    except Exception as exc:  # noqa: BLE001 — any failure is the same fact: it was not read
        unread = type(exc).__name__
    if unread and unreadable_as_absent is not True:
        raise ToggleUnreadable(unread)
    return value if isinstance(value, bool) else None


# ── does it count? ────────────────────────────────────────────────────────────────────────────────

def is_offtopic(*, exempt: bool, refused: bool, shape: bool, judged: "Optional[bool]") -> bool:
    """Was this turn off the subject? Any ONE signal is enough: it was ``refused`` as out of scope, the
    reply had the ``shape`` of an off-topic answer, or a second reader ``judged`` it so (only ``True``
    counts: ``None`` is «not judged»). An ``exempt`` turn never is, whatever the signals say."""
    return not exempt and (bool(refused) or bool(shape) or judged is True)


def counts(role: Any, *, enabled: bool, exempt_roles: "AbstractSet[str]") -> bool:
    """Can this person be paused? Only when the pause is on (the literal ``True``) and their role is not
    one of ``exempt_roles``. The comparison is exact, so a blank, unknown or misspelt role is NOT exempt:
    nobody buys the exemption by losing their role."""
    if isinstance(exempt_roles, str):
        raise ValueError("exempt_roles must be a set of roles, not one string")
    return enabled is True and not (isinstance(role, str) and role in exempt_roles)


class MuteState(enum.Enum):
    """Is this person paused? Compare with a member; a state is never a yes or a no by itself."""

    MUTED = "muted"
    CLEAR = "clear"          #: not paused, or not somebody who can be
    UNKNOWN = "unknown"      #: the buffer did not answer

    def __bool__(self) -> bool:
        raise TypeError("compare a MuteState with one of its members")


def _store_failed(op: str, error: str) -> None:
    log.warning("event=group_offtopic_store_failed op=%s error=%s", op, error)


async def _state(buffer: Any, op: str, person: str, *where: str) -> MuteState:
    read = getattr(buffer, op, None)
    if read is None or not person:
        return MuteState.UNKNOWN
    try:
        answer = await read(*where, person)
    except Exception as exc:  # noqa: BLE001 — a store read never costs the turn
        _store_failed(op, type(exc).__name__)
        return MuteState.UNKNOWN
    if answer is True:
        return MuteState.MUTED
    return MuteState.CLEAR if answer is False else MuteState.UNKNOWN


async def mute_state(buffer: Any, tenant_id: str, channel: str, room: str, author_id: str, role: Any, *,
                     enabled: bool, exempt_roles: "AbstractSet[str]") -> MuteState:
    """Is this member paused in this ROOM? :attr:`MuteState.CLEAR` without asking when the pause is off or
    the person cannot be paused; :attr:`MuteState.UNKNOWN` when the buffer is absent, fails, or answers
    something that is not a bool, and when the person has no id. Never raises for the buffer."""
    if not counts(role, enabled=enabled, exempt_roles=exempt_roles):
        return MuteState.CLEAR
    return await _state(buffer, "is_muted", author_id, tenant_id, channel, room)


async def dm_mute_state(buffer: Any, tenant_id: str, channel: str, user_id: str, role: Any, *,
                        enabled: bool, exempt_roles: "AbstractSet[str]") -> MuteState:
    """:func:`mute_state` for a PRIVATE chat, which has no room."""
    if not counts(role, enabled=enabled, exempt_roles=exempt_roles):
        return MuteState.CLEAR
    return await _state(buffer, "is_dm_muted", user_id, tenant_id, channel)


# ── the count, and what is said when it closes ────────────────────────────────────────────────────

@dataclass(frozen=True)
class PauseTexts:
    """What the host says when a pause begins: ``named`` with one ``{name}`` in it, and ``unnamed`` for a
    person whose name is not known."""

    named: str
    unnamed: str

    def __post_init__(self) -> None:
        if "{name}" not in self.named or "{name}" in self.unnamed:
            raise ValueError("named carries {name} and unnamed does not")

    def line(self, label: str, name_form: "Callable[[str], str]") -> str:
        """The text for this person. ``name_form`` is the host's form of a name somebody typed; a label it
        reads as no name takes the sentence without one."""
        name = str(name_form(label) or "").strip()
        return self.named.replace("{name}", name) if name else self.unnamed


async def _note(buffer: Any, op: str, person: str, *where: str) -> "Optional[int]":
    """Record one off-topic turn; how many are in the window, or ``None`` when it could not be."""
    note = getattr(buffer, op, None)
    if note is None or not person:
        return None
    try:
        return int(await note(*where, person))
    except Exception as exc:  # noqa: BLE001 — a store write never costs the turn
        _store_failed(op, type(exc).__name__)
        return None


async def note_and_pause_text(buffer: Any, tenant_id: str, channel: str, room: str, author_id: str,
                              role: Any, *, enabled: bool, exempt_roles: "AbstractSet[str]", limit: int,
                              texts: PauseTexts, name_form: "Callable[[str], str]",
                              author_label: str = "") -> str:
    """Record one off-topic turn in a ROOM and return what to say when THIS one closes the count
    (``""`` otherwise). ``limit`` is the buffer's own ``RoomLimits.offtopic_hits``. Nothing is recorded
    while the pause is off or for somebody who cannot be paused, and a count that could not be kept
    announces nothing."""
    whole(limit, "limit")
    if not counts(role, enabled=enabled, exempt_roles=exempt_roles):
        return ""
    count = await _note(buffer, "note_offtopic", author_id, tenant_id, channel, room)
    if count is None or count < limit:
        return ""
    log.info("event=group_author_muted")
    return texts.line(author_label, name_form)


async def note_dm_and_pause_text(buffer: Any, tenant_id: str, channel: str, user_id: str, role: Any, *,
                                 enabled: bool, exempt_roles: "AbstractSet[str]", limit: int,
                                 texts: PauseTexts, name_form: "Callable[[str], str]",
                                 author_label: str = "") -> str:
    """:func:`note_and_pause_text` for a PRIVATE chat, which has no room."""
    whole(limit, "limit")
    if not counts(role, enabled=enabled, exempt_roles=exempt_roles):
        return ""
    count = await _note(buffer, "note_dm_offtopic", user_id, tenant_id, channel)
    if count is None or count < limit:
        return ""
    log.info("event=private_author_muted")
    return texts.line(author_label, name_form)
