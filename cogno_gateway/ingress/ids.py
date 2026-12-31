"""
cogno_gateway.ingress.ids — which conversation a message belongs to.

A conversation key is ``<tenant>:<channel family>:<sender>``, and for one author in a group room
``<tenant>:<channel family>:g:<room>:<author>``. Everything a host remembers of a person hangs on it, so
there is ONE derivation, for the webhook that receives a message and for whatever writes to that person
later. Two derivations fail without an error: the message is delivered, and the answer lands in a thread
nobody reads.

**The bytes are a compatibility contract.** A host stores these keys, so a version that composed one
differently would orphan every stored conversation. ``tests/unit/test_ingress_ids.py`` pins them.

**One key, one conversation.** The parts are joined with ``:``, so a part that is blank, or that carries the
separator where another part begins, could read as somebody else's key. Those raise :class:`AmbiguousId`,
which names the part and never its value. The sender of a web widget is chosen by the browser, which is why
this is checked here and not left to the caller.

**One key is not one person.** A key is as good as the id it is made of. The spellings of ONE WhatsApp number
with its country code meet in one key; a person the provider knows by two ids has two keys, and nothing here
can tell that they are the same:

* a number and the opaque id that hides it (``<id>@lid``, or the ``US.<id>`` of the Cloud API);
* a Brazilian mobile number with and without the ninth digit;
* a number written without its country code, or with ``00`` or ``(0)`` in it.

A host that knows two ids are one person joins them itself, and passes the one it chose.
"""

from __future__ import annotations

import re
import unicodedata
from contextlib import suppress
from typing import Callable, Optional

__all__ = [
    "CLOUD_API_PROVIDERS",
    "GROUP_SESSION_MARK",
    "PROVIDER_FAMILY",
    "AmbiguousId",
    "canonical_provider",
    "canonical_sender_id",
    "channel_family",
    "feedback_conversation",
    "group_line_like",
    "group_line_sql",
    "group_room_key",
    "group_room_key_sql",
    "group_session_id",
    "group_session_prefix",
    "is_cloud_api",
    "is_group_session_line",
    "like_prefix_pattern",
    "normalize_whatsapp_id",
    "same_whatsapp_id",
    "sender_sha",
    "session_id_for",
]

#: ``(identifier) -> digest``: how an identifier is written in a log line.
Digest = Callable[[str], str]

#: Configuration names → the family of the adapter that serves them. A name that is not here is its own
#: family, in lower case.
PROVIDER_FAMILY = {
    "whatsapp_evo": "whatsapp",
    "evolution": "whatsapp",
    "whatsapp_cloud": "whatsapp",
    "cloud": "whatsapp",
    "meta": "whatsapp",
}
#: The names of Meta's official Cloud API.
CLOUD_API_PROVIDERS = frozenset({"whatsapp_cloud", "cloud", "meta"})

#: What a group key carries between the channel family and the room, and no 1:1 key does.
GROUP_SESSION_MARK = ":g:"

#: What ends the user part of a WhatsApp address: the agent and the linked device it was sent from. They are
#: numbers, and none of their digits is of the phone.
_DEVICE = re.compile(r"(?:(?<=\d)_\d+)?(?::\d+)?\Z")
#: What people and address books write around the digits of a phone, by Unicode category: spaces, brackets,
#: dashes, and the invisible direction marks that a copied number brings along. Besides ``+`` and ``.``.
_AROUND_DIGITS = frozenset({"Zs", "Ps", "Pe", "Pd", "Cf"})
#: The most digits a phone number has, country code included.
_LONGEST_PHONE = 15
#: A user id of the Cloud API, ``US.<id>``. Its letters may differ by case alone.
_SCOPED_ID = re.compile(r"[A-Z]{2}(?:\.[A-Za-z0-9]+)+")
#: A column, or ``table.column``: the only thing interpolated into SQL here.
_SQL_COLUMN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?")


class AmbiguousId(ValueError):
    """A part that would let two conversations share one key, or that names nobody for certain. Says which
    part, never what it held."""


# ── channels ───────────────────────────────────────────────────────────────────
def channel_family(value: str) -> str:
    """The adapter family of a configured provider or an adapter's name: ``whatsapp_evo`` and
    ``whatsapp_cloud`` are both ``whatsapp``."""
    name = (value or "").strip().lower()
    return PROVIDER_FAMILY.get(name, name)


def is_cloud_api(provider: str) -> bool:
    """Whether a configured provider is Meta's official Cloud API, under any of its names."""
    return (provider or "").strip().lower() in CLOUD_API_PROVIDERS


def canonical_provider(value: str) -> str:
    """How the channel is stamped on a contact: upper case, no spaces around it."""
    return (value or "").strip().upper()


# ── people ────────────────────────────────────────────────────────────────────
def _phone(text: str, marks: str = "+.") -> "Optional[str]":
    """The digits of a phone number as people write it, or ``None`` for a text that is not one: it has a
    letter, or no digit, or the sign of a group id in front.

    Raises :class:`AmbiguousId` for digits that something else keeps apart (``:``, ``/``, ``,``), and for
    more of them than a phone has: two numbers, or a number and something that is not of it."""
    digits = "".join(c for c in text if c.isdecimal())
    if not digits or any(c.isalpha() for c in text) or unicodedata.category(text[0]) == "Pd":
        return None
    if digits != text and (len(digits) > _LONGEST_PHONE or not all(
            c.isdecimal() or c.isspace() or c in marks or unicodedata.category(c) in _AROUND_DIGITS
            for c in text)):
        raise AmbiguousId("the sender is not one phone number")
    return digits


def normalize_whatsapp_id(value: str) -> str:
    """One form for the ways a WhatsApp contact is written: a phone JID, whatever device it was sent from,
    ``+44 7700 …`` and bare digits all become the digits.

    What is not a phone keeps its form, because its digits are not a number anybody can be reached at: an
    opaque ``<id>@lid`` (without the device), a ``@username`` and an id with a letter in it, in lower case,
    and the Cloud API's ``US.<id>`` to the letter. Raises :class:`AmbiguousId` for what cannot be read as
    one contact: nothing is guessed out of it."""
    text = (value or "").strip()
    low = text.lower()
    user, at, host = low.rpartition("@")
    if at and host in ("s.whatsapp.net", "lid"):
        user = _DEVICE.sub("", user, count=1)
        if not user:
            raise AmbiguousId("the sender is blank")
        # A program writes an address, so a "." there is not punctuation: it may begin the agent's number.
        phone = _phone(user, marks="+") if host != "lid" else None
        return phone or f"{user}@{host}"
    if at:
        return low
    return (_phone(text) if text else None) or (text if _SCOPED_ID.fullmatch(text) else low)


def same_whatsapp_id(a: str, b: str) -> bool:
    """Whether two WhatsApp ids name the same contact. A blank or an ambiguous one names nobody."""
    try:
        left = normalize_whatsapp_id(a)
        return bool(left) and left == normalize_whatsapp_id(b)
    except AmbiguousId:
        return False


def canonical_sender_id(provider_or_channel: str, sender: str) -> str:
    """The one spelling of a sender that goes into a key.

    The space around an id is not of the id, on any channel: no provider sends one, and an id that somebody
    pasted with it would be a second person. Beyond that only WhatsApp writes one contact several ways
    (:func:`normalize_whatsapp_id`, which may raise :class:`AmbiguousId`); every other id, and anything that
    is neither a phone nor an address, is returned as it came."""
    who = sender.strip() if isinstance(sender, str) else sender
    if not who or channel_family(provider_or_channel) != "whatsapp":
        return who
    if "@" not in who and _phone(who) is None:
        return who
    return normalize_whatsapp_id(who)


def sender_sha(channel: Optional[str], sender: Optional[str], *, digest: Digest) -> str:
    """How a sender is written in a log line: ``digest`` of the CANONICAL id, so a JID and the bare digits of
    one contact give the same value, or of an ambiguous one as it came. ``""`` for a blank sender and when
    ``digest`` fails: a log field is never the reason a delivery dies."""
    try:
        who = str(sender or "")
        with suppress(AmbiguousId):
            who = canonical_sender_id(str(channel or ""), who)
        return str(digest(who)) if who else ""
    except Exception:  # noqa: BLE001 — see above
        return ""


def log_sha(value: str, digest: "Optional[Digest]") -> str:
    """Any other identifier in a log line: its digest, or ``-`` when there is none to be had."""
    try:
        return "-" if digest is None else str(digest(value)) or "-"
    except Exception:  # noqa: BLE001 — a log field never replaces what is being logged
        return "-"


def log_name(value: str) -> str:
    """A configured name in a log line, or ``-`` for one that is not a plain word: it may be what somebody
    typed."""
    name = str(value or "").strip().lower()
    return name if name.isascii() and name.isidentifier() and len(name) <= 40 else "-"


# ── the key ────────────────────────────────────────────────────────────────────
def _head(tenant_id: str, provider_or_channel: str) -> str:
    """``<tenant>:<family>``, the start of every key."""
    family = channel_family(provider_or_channel)
    if tenant_id is None or not str(tenant_id).strip():
        raise AmbiguousId("the tenant is blank")
    if ":" in str(tenant_id):
        raise AmbiguousId("the tenant carries the separator")
    if ":" in family:
        raise AmbiguousId("the channel carries the separator")
    if family == "g":
        raise AmbiguousId("the channel reads as the group mark")
    return f"{tenant_id}:{family}"


def session_id_for(tenant_id: str, provider_or_channel: str, sender: str, *, prefix: str = "") -> str:
    """The key of ``sender``'s own conversation with this tenant on this channel.

    The two sides that need it read different sources: a webhook has the adapter's name and a JID, and
    whoever writes first has the stored contact, with a configuration name and a number somebody typed.
    Both get the same key here when they hold the same id (*One key is not one person*, above).

    Raises :class:`AmbiguousId` for a blank tenant or sender, a tenant or channel with the separator in it, a
    sender that would make the key read as a group's, and a WhatsApp one that is not clearly one contact. No
    option composes one of those: two people, or two tenants, would share one conversation."""
    who = canonical_sender_id(provider_or_channel, sender)
    head = _head(tenant_id, provider_or_channel)
    if who is None or not str(who).strip():
        raise AmbiguousId("the sender is blank")
    if GROUP_SESSION_MARK in f":{who}":
        raise AmbiguousId("the sender reads as a group room")
    return f"{prefix}{head}:{who}"


def feedback_conversation(tenant_id: str, provider_or_channel: str, chat_id: str) -> str:
    """The conversation half of a link from a sent message to the turn it answered.

    A provider's message id is unique inside ONE chat on some channels (each Telegram chat counts from 1),
    so the id alone would let one contact's reaction score another contact's turn. Whoever stores the link
    and whoever reads it back ask here with the same three values. ``""`` when there is no such
    conversation: that link is not written and finds nothing."""
    if not (tenant_id or "").strip() or not (chat_id or "").strip():
        return ""
    try:
        return session_id_for(tenant_id, provider_or_channel, chat_id)
    except AmbiguousId:
        return ""


def group_session_prefix(tenant_id: str, provider_or_channel: str, room: str, *, prefix: str = "") -> str:
    """What the keys of every author of ONE room start with, so a room's total is a sum over it.

    Raises :class:`AmbiguousId` like :func:`session_id_for`, and for a room that is blank or carries the
    separator (the room is read back up to the next one)."""
    head = _head(tenant_id, provider_or_channel)
    if room is None or not str(room).strip():
        raise AmbiguousId("the room is blank")
    if ":" in str(room):
        raise AmbiguousId("the room carries the separator")
    return f"{prefix}{head}{GROUP_SESSION_MARK}{room}:"


def group_session_id(tenant_id: str, provider_or_channel: str, room: str, author: str, *,
                     prefix: str = "") -> str:
    """The key of ONE author in ONE room: each member's held state and transcript stay their own.

    It ends in ``:<author>``, which is how erasing a person finds it. A blank author raises
    :class:`AmbiguousId`: that key would be shared by everybody the provider did not name."""
    head = group_session_prefix(tenant_id, provider_or_channel, room, prefix=prefix)
    if author is None or not str(author).strip():
        raise AmbiguousId("the author is blank")
    return head + str(author)


# ── reading a key back ────────────────────────────────────────────────────────────
def like_prefix_pattern(prefix: str) -> str:
    """The ``LIKE`` pattern of "starts with ``prefix``", its wildcards escaped: one left as it is would widen
    a query to rows of somebody else."""
    return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def group_line_like(tenant_id: str, *, like_prefix: Callable[[str], str] = like_prefix_pattern) -> str:
    """The ``LIKE`` pattern of every group key of ``tenant_id``. The two wildcards stand for the channel and
    for the room and author; the tenant is literal."""
    return like_prefix(f"{tenant_id}:") + GROUP_SESSION_MARK + "%"


def _column(name: str) -> str:
    if not isinstance(name, str) or not _SQL_COLUMN.fullmatch(name):
        raise ValueError("not a column name")
    return name


def group_line_sql(column: str, tenant_id: str, *,
                   like_prefix: Callable[[str], str] = like_prefix_pattern) -> "tuple[str, list]":
    """The SQL condition, with its parameters, that keeps the group keys of ``tenant_id``.

    ``column`` is written into the statement, so it must be a plain ``column`` or ``table.column``;
    anything else raises ``ValueError``."""
    return f"{_column(column)} LIKE %s", [group_line_like(tenant_id, like_prefix=like_prefix)]


def is_group_session_line(session_id: str, tenant_id: str) -> bool:
    """:func:`group_line_sql` in Python: is this a group key of ``tenant_id``?"""
    return session_id.startswith(f"{tenant_id}:") and GROUP_SESSION_MARK in session_id


def group_room_key(session_id: str) -> "Optional[str]":
    """The room of a group key, the id the provider gave it, or ``None`` for any other key."""
    start = session_id.find(GROUP_SESSION_MARK)
    if start < 0:
        return None
    return session_id[start + len(GROUP_SESSION_MARK):].split(":", 1)[0] or None


def group_room_key_sql(column: str) -> "tuple[str, list]":
    """:func:`group_room_key` as a SQL expression with its parameters. ``column`` as in
    :func:`group_line_sql`."""
    return f"split_part(split_part({_column(column)}, %s, 2), %s, 1)", [GROUP_SESSION_MARK, ":"]
