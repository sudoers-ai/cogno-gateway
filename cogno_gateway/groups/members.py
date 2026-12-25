"""
cogno_gateway.groups.members — who is known to be in a room, the import that links contacts to one, and the
name a room may take from its provider.

**Being in a room does not make somebody a contact.** :func:`import_members` reads the participants of a
WhatsApp room, links the ones the application already knows, and REPORTS the others, masked. It writes only
with ``apply``, and creates a contact for a stranger only with ``register``, a ``guests`` rule and a ceiling,
all of them given for that call. A person who never wrote to the bot asked for nothing.

**Two ids are one person when their ``person_key`` is the same.** The application passes that function (a
WhatsApp contact may be stored as a bare number and speak as a phone id); an id whose key is ``""`` is nobody.
It is a key and not a comparison of two ids so that the work grows with the room and not with its square.

**No id, phone, label or room ever reaches a log line, and none is in a ``repr``.** The lines carry counts and
closed codes.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Iterable, Mapping, Optional, Protocol, Sequence

from cogno_gateway.groups.registry import (BOT_LID_READ_S, Group, GroupStore, _answer_within, _id, _named,
                                           _owners_and_members, group_name_problem, strip_device_suffix)

__all__ = [
    "GROUP_NAME_SUBJECT_OUTCOMES",
    "GuestBirth",
    "IMPORTED_ROOMS_KEY",
    "IMPORT_OUTCOMES",
    "ImportReport",
    "MemberDirectory",
    "ROOM_MEMBER_SOURCES",
    "RoomMember",
    "buffer_speakers",
    "contact_groups",
    "guest_label_for_number",
    "guest_with_room_persona",
    "import_members",
    "imported_rooms_of",
    "known_room_members",
    "mask_member",
    "only_those_there_now",
    "read_group_owner_ids",
    "record_group_name_from_subject",
    "with_room_added",
    "with_room_removed",
]

logger = logging.getLogger(__name__)


class MemberDirectory(Protocol):
    """The contacts of each tenant, as :func:`import_members` uses them. A contact is the application's own
    object: ``user_id``, ``label`` and the mapping ``extra`` are what is read of it."""

    async def list_identities(self, tenant_id: str) -> "Sequence[Any]":
        """Every contact of the tenant."""
        ...

    async def patch_extra(self, tenant_id: str, user_id: str, patch: "dict[str, Any]") -> bool:
        """Merge ``patch`` into the contact's ``extra``; ``False`` when there is no such contact."""
        ...

    async def upsert(self, tenant_id: str, identity: Any) -> None:
        """Write a contact, replacing the one with its id."""
        ...


# ── the rooms a contact is linked to ──────────────────────────────────────────────────────────

#: The key of a contact's ``extra`` that holds the ids of the rooms it was imported into. A list: one person
#: is in several rooms.
IMPORTED_ROOMS_KEY = "imported_from_groups"


def _rooms(value: Any) -> "list[str]":
    return [str(r) for r in value if str(r or "").strip()] if isinstance(value, (list, tuple)) else []


def imported_rooms_of(extra: Any) -> "tuple[str, ...]":
    """The rooms a contact was imported into, in the order they are kept and with the blanks out. The ONE reader
    of :data:`IMPORTED_ROOMS_KEY`: whatever is not a list there is no room at all."""
    return tuple(_rooms(extra.get(IMPORTED_ROOMS_KEY))) if isinstance(extra, dict) else ()


def contact_groups(extra: Any, rooms: "Mapping[str, str]", *,
                   fold: "Callable[..., str]") -> "list[dict[str, str]]":
    """The rooms of :func:`imported_rooms_of` that still exist in ``rooms`` (``group_id`` to name), each as
    ``{"group_id", "name"}``, by folded name and then id. A room the tenant deleted is left out, and one with no
    name keeps ``""``. ``fold`` is called as ``fold(name, collapse_whitespace=True)``."""
    names = {_id(room): str(name or "") for room, name in rooms.items()}
    out = [{"group_id": room, "name": names[room]} for room in imported_rooms_of(extra) if room in names]
    return sorted(out, key=lambda g: (fold(g["name"], collapse_whitespace=True), g["group_id"]))


def with_room_added(rooms: Any, room: str) -> "list[str]":
    """The rooms with ``room`` among them, sorted and each once. A blank ``room`` adds nothing."""
    return sorted({*_rooms(rooms), *_rooms([str(room or "").strip()])})


def with_room_removed(rooms: Any, room: str) -> "list[str]":
    """The rooms without ``room``, sorted and each once: how a deleted room leaves every contact."""
    return sorted(set(_rooms(rooms)) - {str(room or "").strip()})


# ── who a person that came through a room is born as ──────────────────────────────────────────

def guest_label_for_number(number: str, base: str) -> str:
    """What a contact nobody named is called: ``base`` and the last four digits of their number, so that a room
    full of them can be told apart. ``base`` alone for an id with no digits."""
    tail = "".join(ch for ch in (number or "").split("@", 1)[0] if ch.isdigit())[-4:]
    return f"{base} {tail}" if tail else base


@dataclass(frozen=True)
class GuestBirth:
    """How a contact that comes through a room is made: ``identity`` is the application's own constructor
    (called with ``label``, ``role``, ``user_id``, ``allowed_personas`` and ``extra``), ``role`` the one it gives
    somebody it does not know, and ``label`` what it calls them before they have a name."""

    identity: "Callable[..., Any]"
    role: str
    label: str


def guest_with_room_persona(user_id: str, *, persona_id: str, provider: str, guests: GuestBirth,
                            extra: "Optional[Mapping[str, Any]]" = None) -> Any:
    """The contact a person who came through a ROOM is born as: ``guests.role``, enabled, and marked for the
    room's persona and no other. A value; the caller writes it. ``extra`` is merged last. Raises
    ``ValueError`` with no id, no role or no persona: a contact with none of the last two is one nothing
    restricts."""
    user_id = _id(user_id)
    if not (_named(user_id) and _named(persona_id) and _named(guests.role)):
        raise ValueError("a contact that came through a room needs an id, a role and the room's persona")
    return guests.identity(
        label=guest_label_for_number(user_id, guests.label), role=guests.role, user_id=user_id,
        allowed_personas=(persona_id,), extra={"provider": provider, "is_enabled": True, **dict(extra or {})})


# ── the import ────────────────────────────────────────────────────────────────────────────────

#: What :func:`import_members` says of the read, a closed list: ``ok``; ``empty``, the room listed nobody;
#: ``read_failed``, ``timeout`` and ``no_channel``, there was no answer, not in time, or nobody to ask (a bot
#: may never list a Telegram room). Only ``ok`` writes.
IMPORT_OUTCOMES = ("ok", "empty", "read_failed", "timeout", "no_channel")


def _reachable_number(phone: str) -> str:
    """A member's phone as it came, when it is one a later message could arrive from; ``""`` for a hidden id
    (``@lid``) and for no phone at all."""
    p = (phone or "").strip()
    if "@lid" in p.lower():
        return ""
    return p if any(ch.isdigit() for ch in p.split("@", 1)[0]) else ""


def mask_member(sender: str) -> str:
    """An id with all but its last four characters behind bullets (all of it when it is that short), its host
    left out: enough for an operator to recognise a contact, and not the number. For the answer they read,
    never for a log line or a prompt."""
    local = (sender or "").strip().split("@", 1)[0]
    token = "".join(ch for ch in local if ch.isdigit()) or local
    keep = token[-4:] if len(token) > 4 else ""
    return "•" * min(max(len(token) - len(keep), 1), 8) + keep


@dataclass(frozen=True)
class ImportReport:
    """What :func:`import_members` found and did. Counts, and no id: ``found`` participants besides the bot;
    ``existing``, the contacts among them; ``linked``, how many of those were linked now; ``registered``, the
    contacts created now; ``not_registered``, the strangers nothing was created for, whose numbers are in
    ``masked`` (:func:`mask_member`) for the operator to read. The counts may be logged, ``masked`` may not.

    ``bot_seen`` says whether the bot was recognised among the participants. When it is ``False`` on an ``ok``
    read, one of the strangers may be the bot itself, and nobody is created unless the caller said so."""

    outcome: str
    found: int = 0
    existing: int = 0
    linked: int = 0
    not_registered: int = 0
    masked: "tuple[str, ...]" = field(default=(), repr=False)
    registered: int = 0
    applied: bool = False
    bot_seen: bool = False


async def _read_participants(
    channel: Any, group_id: str, *, timeout: float,
) -> "tuple[str, tuple[str, ...], tuple[tuple[str, str], ...]]":
    """``(outcome, owner ids, (member id, phone) pairs)`` of a WhatsApp room, the outcome one of
    :data:`IMPORT_OUTCOMES`."""
    group_id = _id(group_id)
    lists_members = getattr(channel, "group_participants", None) is not None
    if not lists_members and getattr(channel, "group_info", None) is None:
        return "no_channel", (), ()

    async def _probe() -> Any:
        if lists_members:
            return await channel.group_participants(group_id)
        owners, members, _subject = await channel.group_info(group_id)
        return owners, members

    said, answer = await _answer_within(_probe, timeout)
    if said != "ok":
        return said, (), ()
    try:
        owners, members = _owners_and_members(answer)
    except Exception:  # noqa: BLE001 — an answer nobody can read is a failed read
        return "read_failed", (), ()
    return ("ok" if members else "empty"), owners, members


async def read_group_owner_ids(channel: Any, group_id: str, *,
                               timeout: float = BOT_LID_READ_S) -> "tuple[str, ...]":
    """The connected instance's own ids, read beside a room, so that the bot's own arrival is not taken for a
    member's. No answer is ``()``."""
    _outcome, owners, _members = await _read_participants(channel, group_id, timeout=timeout)
    return owners


def _ceiling(limit: "Optional[int]", unlimited: bool) -> "Optional[int]":
    """How many contacts an import may create; ``None`` is as many as there are."""
    if limit is None:
        return None if unlimited is True else 0
    return limit if isinstance(limit, int) and not isinstance(limit, bool) else 0


async def import_members(
    channel: Any, tenant_id: str, group: Group, directory: Any, *,
    resolve: "Callable[[str, str, str], Awaitable[Any]]", person_key: "Callable[[str], str]",
    apply: bool = False, register: bool = False, guests: "Optional[GuestBirth]" = None,
    register_limit: "Optional[int]" = None, unlimited_registrations: bool = False,
    register_without_seeing_the_bot: bool = False, register_over_a_contact: bool = False,
    timeout: float = BOT_LID_READ_S,
) -> ImportReport:
    """Link a WhatsApp room's participants who are ALREADY contacts to the room, and report the others.

    ``directory`` is a :class:`MemberDirectory`; ``resolve(tenant_id, "whatsapp", sender)`` answers the contact a
    message from ``sender`` would be read as, or ``None``: use the rule of the application's own entry, so that
    nobody is a stranger here and a contact there. The bot is left out, by its id in the room and by the
    instance's own number. Nothing is sent to anybody.

    Without ``apply`` nothing is written: the counts are a preview. With it, each contact found gains the room
    in its ``extra`` (:data:`IMPORTED_ROOMS_KEY`), beside the ones it had, and nothing else of it changes.

    **Creating contacts.** With ``apply``, ``register`` and ``guests``, a stranger whose number a later message
    could come from is created (:func:`guest_with_room_persona`) with the room's persona and the link. All of
    this must hold, or they stay in ``not_registered``:

    * the room has a persona;
    * fewer than ``register_limit`` were created. No limit creates nobody; ``unlimited_registrations=True`` is
      how an application without a ceiling says so, and a room of thousands is then thousands of contacts;
    * the bot was recognised among the participants. When it was not, it is one of the strangers;
      ``register_without_seeing_the_bot=True`` creates them all the same, the bot's own number with them;
    * no contact is that person already, by either of their ids as it is written or by its ``person_key``,
      whatever channel the contact belongs to and blocked or not. ``register_over_a_contact=True`` creates
      without looking, and what was kept under that id, role included, is replaced.

    Only the literal ``True`` is a yes in any of the switches. Raises ``ValueError`` when ``group`` is not a room
    of ``tenant_id``, and what ``resolve`` raises, before anything is written."""
    tenant_id = _id(tenant_id)
    if not _named(tenant_id) or getattr(group, "tenant_id", None) != tenant_id:
        raise ValueError("the room is not one of this tenant's")
    outcome, owners, members = await _read_participants(channel, group.group_id, timeout=timeout)
    if outcome != "ok":
        return ImportReport(outcome=outcome)

    bot_in_room = person_key(group.bot_lid) if group.bot_lid else ""
    own_numbers = {person_key(own) for own in map(strip_device_suffix, owners) if own} - {""}

    def _is_bot(mid: str, phone: str) -> bool:
        return ((bot_in_room != "" and person_key(mid) == bot_in_room)
                or person_key(strip_device_suffix(phone)) in own_numbers)

    people = [(mid, phone) for mid, phone in members if not _is_bot(mid, phone)]
    bot_seen = len(people) < len(members)

    contacts: "dict[str, Any]" = {}
    strangers: "list[tuple[str, str]]" = []
    for mid, phone in people:
        contact = await resolve(tenant_id, "whatsapp", phone) if phone else None
        if contact is None and mid:
            contact = await resolve(tenant_id, "whatsapp", mid)
        if contact is None:
            strangers.append((mid, phone))
        else:
            uid = str(getattr(contact, "user_id", "") or "")
            if uid:
                contacts.setdefault(uid, contact)

    linked = 0
    if apply is True and hasattr(directory, "patch_extra"):
        for uid, contact in contacts.items():
            rooms = with_room_added(imported_rooms_of(getattr(contact, "extra", None)), group.group_id)
            try:
                if await directory.patch_extra(tenant_id, uid, {IMPORTED_ROOMS_KEY: rooms}):
                    linked += 1
            except Exception as exc:  # noqa: BLE001 — one link that fails never fails the import
                logger.warning("event=group_member_link_failed error=%s", type(exc).__name__)

    ceiling = _ceiling(register_limit, unlimited_registrations)
    may_create = (apply is True and register is True and guests is not None and _named(group.persona_id)
                  and hasattr(directory, "upsert") and bool(strangers)
                  and (bot_seen or register_without_seeing_the_bot is True))

    def _spelled(*ids: str) -> "set[str]":
        """Each id as it is written and by its key, which another spelling of it shares."""
        return {form for i in ids for form in (i, person_key(strip_device_suffix(i)))} - {""}

    taken = _spelled(*contacts)
    if may_create and register_over_a_contact is not True:
        try:
            taken |= _spelled(*(str(getattr(i, "user_id", "") or "")
                                for i in await directory.list_identities(tenant_id)))
        except Exception as exc:  # noqa: BLE001 — who is there cannot be told: replace nobody
            logger.warning("event=group_member_create_failed error=%s", type(exc).__name__)
            may_create = False

    registered = 0
    left_out: "list[str]" = []
    for mid, phone in strangers:
        number = _reachable_number(phone) if may_create else ""
        who = _spelled(number, mid) if number else set()
        if guests is not None and who and not who & taken and (ceiling is None or registered < ceiling):
            taken |= who
            try:
                await directory.upsert(tenant_id, guest_with_room_persona(
                    number, persona_id=group.persona_id, provider=group.provider, guests=guests,
                    extra={IMPORTED_ROOMS_KEY: with_room_added(None, group.group_id)}))
                registered += 1
                continue
            except Exception as exc:  # noqa: BLE001 — one contact that fails never fails the import
                logger.warning("event=group_member_create_failed error=%s", type(exc).__name__)
        left_out.append(mask_member(phone or mid))

    report = ImportReport(outcome="ok", found=len(people), existing=len(contacts), linked=linked,
                          not_registered=len(left_out), masked=tuple(left_out), registered=registered,
                          applied=apply is True, bot_seen=bot_seen)
    logger.info("event=group_members_imported outcome=%s found=%d existing=%d linked=%d not_registered=%d "
                "registered=%d applied=%s", report.outcome, report.found, report.existing, report.linked,
                report.not_registered, report.registered, report.applied)
    return report


# ── who is known to be in a room ──────────────────────────────────────────────────────────────

#: Where a :class:`RoomMember` is known from: ``spoke`` wrote in the room, ``imported`` was linked to it and
#: has not written, ``both``.
ROOM_MEMBER_SOURCES = ("spoke", "imported", "both")


@dataclass(frozen=True)
class RoomMember:
    """One known member of a room: the provider's id (what a mention marks), the name shown, and where they are
    known from (:data:`ROOM_MEMBER_SOURCES`). The first two are out of the ``repr``."""

    member_id: str = field(repr=False)
    label: str = field(repr=False)
    source: str


async def known_room_members(tenant_id: str, room: str, *, spoke: "Iterable[tuple[str, str]]",
                             identities: Any, person_key: "Callable[[str], str]") -> "list[RoomMember]":
    """Who SPOKE in the room and who was IMPORTED into it, each person once: the speakers in the order given,
    then the imported.

    ``spoke`` is the ``(id, label)`` pairs of whoever wrote there (:func:`buffer_speakers`), and ``identities`` the
    tenant's directory, whose contacts carry the rooms they were imported into. One person in both, by the same
    id or the same ``person_key``, is ``both``. A directory that cannot be read leaves the speakers alone."""
    tenant_id, room = _id(tenant_id), _id(room)
    out: "list[RoomMember]" = []
    by_id: "dict[str, int]" = {}
    by_key: "dict[str, int]" = {}
    for sid, label in spoke:
        member = str(sid or "")
        if member and member not in by_id:
            by_id[member] = len(out)
            by_key.setdefault(person_key(member), len(out))
            out.append(RoomMember(member, str(label or ""), "spoke"))
    by_key.pop("", None)
    try:
        rows = await identities.list_identities(tenant_id)
    except Exception as exc:  # noqa: BLE001 — an unreadable directory is just the speakers
        logger.warning("event=known_room_members_read_failed error=%s", type(exc).__name__)
        return out
    imported: "set[str]" = set()
    for contact in rows or ():
        uid = str(getattr(contact, "user_id", "") or "")
        if not uid or uid in imported or room not in imported_rooms_of(getattr(contact, "extra", None)):
            continue
        label = str(getattr(contact, "label", "") or "")
        at = by_id.get(uid, by_key.get(person_key(uid)))
        if at is not None:
            out[at] = RoomMember(out[at].member_id, out[at].label or label, "both")
        else:
            imported.add(uid)
            out.append(RoomMember(uid, label, "imported"))
    return out


async def only_those_there_now(channel: Any, room: str, members: "Sequence[RoomMember]", *,
                               person_key: "Callable[[str], str]",
                               timeout: float = BOT_LID_READ_S) -> "list[RoomMember]":
    """``members`` without the ones known ONLY from an import who are not in the room now. A link outlives the
    person's stay in the room, and a notice must not name somebody who left.

    The channel is asked once, and only when somebody is known from an import alone. With no answer none of
    those stays."""
    if not any(m.source == "imported" for m in members):
        return list(members)
    outcome, _owners, now = await _read_participants(channel, room, timeout=timeout)
    there = {person_key(one) for pair in now for one in pair if one} - {""}
    kept = [m for m in members if m.source != "imported" or person_key(m.member_id) in there]
    if len(kept) < len(members):
        logger.info("event=imported_members_left_out outcome=%s count=%d", outcome, len(members) - len(kept))
    return kept


def buffer_speakers(lines: Any) -> "list[tuple[str, str]]":
    """Who wrote the lines of a room, the bot left out: ``(author_id, author_label)``, each author once and in
    the order they first spoke."""
    out: "dict[str, str]" = {}
    for line in lines or ():
        author = str(getattr(line, "author_id", "") or "")
        if author and author not in out and not getattr(line, "from_bot", False):
            out[author] = str(getattr(line, "author_label", "") or "")
    return list(out.items())


# ── the name a room takes from its provider ───────────────────────────────────────────────────

#: What :func:`record_group_name_from_subject` answers, a closed list. ``filled``: the room had no name and has
#: one. ``kept``: it had one already. ``no_subject``: there was nothing to name it with. ``invalid``: not a
#: name (:func:`~cogno_gateway.groups.registry.group_name_problem`). ``reserved``: the prompt guard would change
#: it. ``taken``: another room of the tenant has the same one.
GROUP_NAME_SUBJECT_OUTCOMES = ("filled", "kept", "taken", "invalid", "reserved", "no_subject")


async def record_group_name_from_subject(
    store: GroupStore, tenant_id: str, group_id: str, subject: str, *, max_chars: int,
    guard: "Callable[[str], str]", fold: "Callable[..., str]",
) -> str:
    """Name a room that has no name after its ``subject``, text a MEMBER typed, and say what was done, one of
    :data:`GROUP_NAME_SUBJECT_OUTCOMES`; the text itself is never in the answer nor in a log.

    In order: it is not blank; it is a name (``group_name_problem``, at most ``max_chars``); ``guard``, the
    application's prompt guard, gives it back unchanged, so nothing that would forge a line of a prompt is ever a
    room's name, and a guard that raises refuses it; no other room of the tenant has the same name, compared as
    ``fold(name, collapse_whitespace=True, strip=True)``. The write never replaces a name."""
    tenant_id, group_id = _id(tenant_id), _id(group_id)
    subject = str(subject or "").strip()
    if not subject:
        return "no_subject"
    if group_name_problem(subject, max_chars=max_chars) is not None:
        return "invalid"
    try:
        if guard(subject) != subject:
            return "reserved"
    except Exception:  # noqa: BLE001 — a guard that breaks has not let it through
        return "reserved"

    def _same(name: Any) -> str:
        return fold(str(name or ""), collapse_whitespace=True, strip=True)

    folded = _same(subject)
    if any(g.group_id != group_id and _same(g.name) == folded for g in await store.list_groups(tenant_id)):
        return "taken"
    filled = await store.record_name_if_empty(tenant_id, group_id, subject)
    return "filled" if filled is not None else "kept"
