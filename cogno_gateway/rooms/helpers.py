"""
cogno_gateway.rooms.helpers — the doors a TURN uses, where the buffer never costs the turn.

A :class:`~cogno_gateway.rooms.buffer.RoomBuffer` raises when it cannot answer. A turn in progress
cannot stop for that, so each function here turns a failure into its QUIET answer and says so in one
log line with the exception's class: no context to read, a quoted message that is not the bot's (it
calls nobody), and, for whoever is about to speak without being asked, «the bot just spoke».

:func:`record_bot_send` is the ONE definition of the bot's own line in a room. A send that leaves no
line here is one a member can answer and not be heard.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable, Iterable, Optional, Sequence

from cogno_gateway.rooms.buffer import RoomBuffer, RoomLine, bot_message_id
from cogno_gateway.rooms.keys import id_text

__all__ = [
    "best_effort_append",
    "best_effort_bot_sent_within",
    "best_effort_recent",
    "best_effort_replied_to_bot",
    "record_bot_send",
    "room_digests",
    "strip_speaker_label",
]

log = logging.getLogger(__name__)

_COLONS = (":", "\uff1a")          # the colon, and the full-width one a model sometimes writes


def strip_speaker_label(reply: str, labels: "Sequence[str]", *,
                        fold: "Callable[[str], str]") -> str:
    """Remove ONE leading «<label>:» that a room's reply copied from a «label: text» transcript.

    A model shown the room as ``<label>: <text>`` lines imitates the form and opens its answer with the
    name it was given. This removes exactly that, and only that:

    * one label, at the very START, up to the first colon, with no line break inside it;
    * only when it is, after ``fold`` (the host's accent and case folding), one of ``labels``: the names
      the room could have shown for the bot. A sentence that merely holds a colon is left alone;
    * NEVER to an empty reply: when the label is all there is, the reply comes back as it was.

    Pure, and linear in the reply."""
    if not reply:
        return reply
    wanted = {fold(label) for label in labels if label and str(label).strip()}
    if not wanted:
        return reply
    found = [at for at in (reply.find(colon) for colon in _COLONS) if at >= 0]
    if not found:
        return reply
    head = reply[:min(found)]
    label = head.strip()
    if not label or "\n" in label or fold(label) not in wanted:
        return reply
    rest = reply[len(head) + 1:].lstrip()
    return rest or reply


def room_digests(lines: "Iterable[RoomLine]", *,
                 digests_in: "Callable[[str], Iterable[str]]") -> "list[str]":
    """The digests of the personal data WRITTEN in this room by its members (never the bot's lines), each
    once: what was written in a room may come back to it. ``digests_in`` is the host's detector, and gives
    digests, never values. A line it cannot read adds nothing, which allows less."""
    out: "list[str]" = []
    for line in lines:
        if line.from_bot:
            continue
        try:
            out.extend(sorted(digests_in(line.text or "")))
        except Exception as exc:  # noqa: BLE001 — an allowlist never costs a turn; fewer is stricter
            log.warning("event=group_room_digest_failed error=%s", type(exc).__name__)
    return list(dict.fromkeys(out))


def _failed(op: str, error: str) -> None:
    log.warning("event=group_room_buffer_failed op=%s error=%s", op, error)


async def best_effort_append(buffer: "Optional[RoomBuffer]", tenant_id: str, channel: str, room: str,
                             line: RoomLine) -> bool:
    """Append, and never let the buffer cost the turn. ``False`` when nothing was kept."""
    if buffer is None:
        return False
    try:
        return bool(await buffer.append(tenant_id, channel, room, line))
    except Exception as exc:  # noqa: BLE001 — see the docstring
        _failed("append", type(exc).__name__)
        return False


async def record_bot_send(buffer: "Optional[RoomBuffer]", tenant_id: str, channel: str, room: str, *,
                          sent: Any, text: str, bot_label: str, answered: str = "", in_reply_to: str = "",
                          clock: "Callable[[], float]" = time.time) -> bool:
    """The bot's OWN send into a room joins that room's buffer: call it for EVERY send whose destination
    is a room, whether a turn made it or not.

    The next caller reads what the room read, and a reply that quotes the send is recognised as a reply TO
    THE BOT only through this line, whose ids the buffer remembers long after the line left the context.

    * ``sent`` is what the channel returned (:class:`~cogno_gateway.types.SendResult`): a failed send, or
      one without an id, writes nothing. A text sent in chunks gives every id to ONE line;
    * ``channel`` is the name the room's inbound messages carry, because that is the key a reader builds;
    * ``bot_label`` is how the host names the bot in its transcripts; the buffer cuts ``text``;
    * ``answered`` is the person the line leaves the buffer WITH
      (:meth:`~cogno_gateway.rooms.buffer.RoomBuffer.purge_author`): who the reply answered, or whom the
      notice is about; ``""`` when it names nobody;
    * ``in_reply_to`` is the provider id of the message this send answered, for the long store only.

    Best-effort: it never raises, and never costs a send that already went out."""
    given = getattr(sent, "message_ids", None)
    sent_ids = list(given) if isinstance(given, (list, tuple)) else []
    if not (getattr(sent, "ok", False) is True and sent_ids and sent_ids[0]):
        return False
    bot_ids = tuple(bot_message_id(i) for i in sent_ids if i)
    return await best_effort_append(
        buffer, tenant_id, channel, room,
        RoomLine(message_id=bot_ids[0], author_id="", author_label=bot_label,
                 text=str(text or ""), ts=clock(), from_bot=True, bot_ids=bot_ids,
                 answered=str(answered or ""), in_reply_to=str(in_reply_to or "")))


async def best_effort_recent(buffer: "Optional[RoomBuffer]", tenant_id: str, channel: str, room: str, *,
                             exclude: str = "") -> "list[RoomLine]":
    """The room's recent lines without the message ``exclude`` (the calling message is the request
    itself); ``[]`` when the buffer cannot be read."""
    if buffer is None:
        return []
    try:
        calling = id_text(exclude)
        lines = await buffer.recent(tenant_id, channel, room)
    except Exception as exc:  # noqa: BLE001 — a read that fails is a turn with no room context
        _failed("read", type(exc).__name__)
        return []
    return [line for line in lines if line.message_id != calling]


async def best_effort_bot_sent_within(buffer: "Optional[RoomBuffer]", tenant_id: str, channel: str,
                                      room: str, *, seconds: float) -> bool:
    """Did the bot send anything into this room in the last ``seconds``? For a turn nobody asked for,
    which does not speak over what the bot itself just said. What cannot be read is ``True``: the quiet
    side, and an absent buffer is one that cannot be read."""
    try:
        return bool(await buffer.bot_sent_within(  # type: ignore[union-attr]
            tenant_id, channel, room, seconds))
    except Exception as exc:  # noqa: BLE001 — cannot tell → it spoke
        _failed("read", type(exc).__name__)
        return True


async def best_effort_replied_to_bot(buffer: "Optional[RoomBuffer]", tenant_id: str, channel: str,
                                     room: str, *, stanza_id: str) -> bool:
    """Does ``stanza_id`` name one of the BOT's own messages in this room?

    A reply on WhatsApp carries the quoted message's provider id and not who wrote it. The bot's sends are
    the only lines kept under :func:`~cogno_gateway.rooms.buffer.bot_message_id`, so a quoted id that is
    one of them is a reply to the bot. It is asked first of the room's id memory
    (:meth:`~cogno_gateway.rooms.buffer.RoomBuffer.is_bot_message`), which outlives the lines, and then of
    the recent lines, for a buffer that has no memory of ids.

    A member's line never counts, whatever its id says. A buffer that is down, or a blank ``stanza_id``, is
    ``False``: a message that calls nobody."""
    if buffer is None or not stanza_id:
        return False
    target = bot_message_id(stanza_id)
    try:
        remembered = getattr(buffer, "is_bot_message", None)
        if remembered is not None and await remembered(tenant_id, channel, room, stanza_id):
            return True
        lines = await buffer.recent(tenant_id, channel, room)
    except Exception as exc:  # noqa: BLE001 — a read that fails never calls the bot (stricter)
        _failed("read", type(exc).__name__)
        return False
    return any(line.from_bot and (line.message_id == target or target in line.bot_ids)
               for line in lines)
