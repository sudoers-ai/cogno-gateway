"""
cogno_gateway.relay.notifier — a message to somebody who did not just write.

A reply goes back where the message came from. Everything else a host sends (an alert, a note a colleague
asked for, a reminder, a notice to a room) has to answer two questions first, and :class:`Notifier` asks
them in one place: **to whom, on which channel** and **did it go out**.

**To whom.** Nothing is sent without an :class:`Address` the caller resolved: a recipient and the channel
it lives on. :meth:`Notifier.alert` starts from the host's own id of a person and resolves it through the
host's directory; the other methods take the address. An address that says neither its provider nor its
channel's key is refused, because the company's first channel is a guess: a WhatsApp number handed to a
Telegram bot reaches nobody, or somebody else. A key that is no longer registered, or that belongs to
another company, is refused too, never replaced by another number of the same company.

**Did it go out.** Every method answers a :class:`~cogno_gateway.relay.delivery.SendOutcome` and never
raises for a send: sent, rehearsed, not sent, or unknown. A message a REHEARSAL company sends is recorded
and goes nowhere, and says so. A send whose answer was lost is unknown: not a delivery, and not something
to send again.

**What the host does with it.** Five callables, all optional, none of which can cost a message that already
left: ``prepare`` turns the names of a notice into the channel's own mentions, just before the send;
``on_sent`` hears of every message a room got (the room's memory, its history); ``on_usage`` counts it;
``on_told`` hears that a person was spoken to outside their own turn, so what they write next may be an
answer to THIS; ``keep_note`` leaves something for that person's next turn to recall.

A log line has the outcome, a word of :data:`REASONS`, an exception's class and the digests ``digest``
makes: never a word of the message, an address or a name.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional, Protocol, Sequence

from cogno_gateway.relay._log import Digest, digest_of, word_of
from cogno_gateway.relay.delivery import DeliveryState, SendOutcome, state_of
from cogno_gateway.types import Mention, OutboundMessage, Poll

__all__ = [
    "ALERT_SOURCES",
    "Address",
    "MEDIA_CHANNELS",
    "Notifier",
    "NotifierOptions",
    "PUSHLESS_CHANNELS",
    "Prepare",
    "REASONS",
    "RoomSend",
    "SOURCE_CONVERSATION",
    "SOURCE_SYSTEM",
    "Usage",
    "said_outside_a_turn",
]

logger = logging.getLogger(__name__)

#: Who is speaking. A notice of a CONVERSATION (a colleague's note, an opening, an alert that asks to be
#: accepted) may be what the person answers next. One of the SYSTEM (an incident, a condition of the
#: platform) asks nothing. The caller says which in code; it is never read off the text.
SOURCE_CONVERSATION = "conversation"
SOURCE_SYSTEM = "system"
ALERT_SOURCES: "frozenset[str]" = frozenset({SOURCE_CONVERSATION, SOURCE_SYSTEM})

#: The channels that have nobody to push to: the web widget answers "ok" and hands the text to whoever is
#: serving a request, and outside one there is no request.
PUSHLESS_CHANNELS: "frozenset[str]" = frozenset({"web"})
#: The channels whose provider downloads a file from an address.
MEDIA_CHANNELS: "frozenset[str]" = frozenset({"whatsapp", "telegram"})

#: Why a message did not go out, or may not have. Closed set.
REASONS: "frozenset[str]" = frozenset({
    "no_tenant", "no_recipient", "nothing_to_send", "audio_takes_no_text", "poll_needs_options",
    "directory_failed", "no_identity", "rehearsal", "rehearsal_unknown", "no_provider", "no_channel",
    "stale_channel_key", "other_company", "other_family", "registry_failed", "no_push", "prepare_failed",
    "refused", "in_doubt"})


def said_outside_a_turn(source: object) -> bool:
    """Does a delivered notice of ``source`` count as said outside the person's own turn? ``False`` only
    for :data:`SOURCE_SYSTEM`. An unknown source counts: what they write next may be an answer to it."""
    return source != SOURCE_SYSTEM


@dataclass(frozen=True)
class Address:
    """One destination, resolved by the caller: ``recipient`` is the id the CHANNEL sends to (a number, a
    chat, a room), ``provider`` the channel it was seen on, ``channel_key`` the exact registered channel
    when the host knows it. The recipient is not in the ``repr``."""

    recipient: str = field(repr=False)
    provider: str = ""
    channel_key: str = field(default="", repr=False)


@dataclass(frozen=True)
class Usage:
    """One message that left, for whoever counts them. ``kind`` is ``text``, ``media``, ``audio`` or
    ``poll``; ``chars`` the length of its text, never the text."""

    tenant_id: str
    recipient: str = field(repr=False)
    kind: str
    chars: int


@dataclass(frozen=True)
class RoomSend:
    """One message a ROOM got, for the host's memory of that room. ``channel`` is the adapter's name,
    ``result`` what it answered (its ``message_ids`` are how a reply to this message is recognised).
    ``text`` is the text without the channel's mention tokens, ``""`` when the message is a file, a clip or
    a poll. ``answered`` is whom the text names, ``history`` the line a long history keeps in place of a
    clip, ``poll`` the poll."""

    tenant_id: str
    room: str = field(repr=False)
    channel: str
    kind: str
    result: Any = field(repr=False)
    text: str = field(default="", repr=False)
    answered: str = field(default="", repr=False)
    history: str = field(default="", repr=False)
    poll: Optional[Poll] = field(default=None, repr=False)


#: ``(channel, text, mentions, start_at) -> (the text to send, the mentions it carries)``. ``start_at`` is
#: where the text the names were found in begins, after a frame that names the sender.
Prepare = Callable[[Any, str, "list[Mention]", int], "tuple[str, list[Mention]]"]


class Registration(Protocol):
    """One live channel of one company, as the host's registry keeps it."""

    tenant_id: str
    channel: Any
    provider: str


class Registry(Protocol):
    """The host's live channels. ``for_tenant`` is read only under
    :attr:`NotifierOptions.first_channel_when_unknown`."""

    def get(self, key: str) -> "Optional[Registration]": ...
    def for_provider(self, tenant_id: str, provider: str) -> "Optional[Registration]": ...
    def for_tenant(self, tenant_id: str) -> "Optional[Registration]": ...


@dataclass(frozen=True)
class NotifierOptions:
    """What a host may loosen, each by the literal ``True`` and each with what it costs.

    ``first_channel_when_unknown``: an address with no provider goes out on the first channel of the
    company. With two channels that is a coin toss between two different people.
    ``any_channel_of_the_company``: the channel the registry answers is used even when it is of another
    family than the address, or names another company. Safe only when the registry checks both itself.
    ``send_without_text``: a message with no text, no file and no clip is handed to the channel, which may
    answer "ok" to it.
    ``tell_only_when_sent``: ``on_told`` does not hear of a message that MAY have arrived. The person may
    then answer something the host does not know it said.
    ``unlisted_is_refused``: the option of :func:`~cogno_gateway.relay.delivery.may_have_arrived`."""

    first_channel_when_unknown: bool = False
    any_channel_of_the_company: bool = False
    send_without_text: bool = False
    tell_only_when_sent: bool = False
    unlisted_is_refused: bool = False


def _refusal(reason: str) -> SendOutcome:
    return SendOutcome(DeliveryState.NOT_SENT, reason)


def _plain_family(provider: str) -> str:
    return str(provider or "").strip().lower()


class Notifier:
    """Sends for one deployment.

    ``registry`` holds the live channels (:class:`Registry`). ``is_rehearsal(tenant_id)`` names the
    companies whose messages are recorded and never sent; ``None`` says there is none, and it has to be
    said. ``directory`` and ``address_of`` are what :meth:`alert` needs: the host's people, and where one of
    them is written to. ``family`` maps a provider to its adapter's family (``whatsapp_cloud`` and
    ``whatsapp`` are one). ``pushless`` and ``media_channels`` are adapter names."""

    def __init__(self, registry: Any, *, is_rehearsal: "Optional[Callable[[str], bool]]",
                 directory: Any = None, address_of: "Optional[Callable[[Any], Address]]" = None,
                 prepare: Optional[Prepare] = None,
                 on_sent: "Optional[Callable[[RoomSend], Awaitable[Any]]]" = None,
                 on_usage: "Optional[Callable[[Usage], Awaitable[Any]]]" = None,
                 on_told: "Optional[Callable[[str, str, str], Awaitable[Any]]]" = None,
                 keep_note: "Optional[Callable[[str, str, str, str], Awaitable[Any]]]" = None,
                 family: Callable[[str], str] = _plain_family, digest: Optional[Digest] = None,
                 pushless: "frozenset[str]" = PUSHLESS_CHANNELS,
                 media_channels: "frozenset[str]" = MEDIA_CHANNELS,
                 options: NotifierOptions = NotifierOptions()) -> None:
        self._registry = registry
        self._is_rehearsal = is_rehearsal
        self._directory = directory
        self._address_of = address_of
        self._prepare = prepare
        self._on_sent = on_sent
        self._on_usage = on_usage
        self._on_told = on_told
        self._keep_note = keep_note
        self._family = family
        self._digest = digest
        self._pushless = pushless
        self._media_channels = media_channels
        self._options = options

    # ── the doors ────────────────────────────────────────────────────────────────────────────────
    async def alert(self, tenant_id: str, user_id: str, text: str, *, note: str = "",
                    note_category: str = "", source: str = SOURCE_CONVERSATION,
                    media: "Sequence[Any]" = (), audio: Optional[bytes] = None,
                    audio_format: str = "opus") -> SendOutcome:
        """Send ``text`` to the person the host knows as ``user_id``, where the directory says they are.

        ``note`` is kept for their next turn (``keep_note``) once the person is found, whether or not the
        push reached them: what it is about is real either way. ``source`` is who speaks
        (:data:`ALERT_SOURCES`). ``media`` goes in the message; ``audio`` is a clip on its own."""
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            return self._refused("", user_id, _refusal("no_tenant"))
        if not str(user_id or "").strip():
            return self._refused(tenant_id, "", _refusal("no_recipient"))
        if self._directory is None or self._address_of is None:
            return self._refused(tenant_id, user_id, _refusal("no_identity"))
        try:
            person = await self._directory.get(tenant_id, user_id)
            address = self._address_of(person) if person is not None else None
        except Exception as exc:  # noqa: BLE001 — a directory that is down never breaks a turn
            return self._refused(tenant_id, user_id, _refusal("directory_failed"), exc)
        if address is None:
            return self._refused(tenant_id, user_id, _refusal("no_identity"))
        if not isinstance(address, Address) or not str(address.recipient or "").strip():
            return self._refused(tenant_id, user_id, _refusal("no_recipient"))
        outcome = await self._send(tenant_id, address, text, source=source, media=media, audio=audio,
                                   audio_format=audio_format)
        if note and self._keep_note is not None:
            await self._after("keep_note", tenant_id, self._keep_note, tenant_id, user_id, note,
                              note_category)
        return outcome

    async def to_person(self, tenant_id: str, address: Address, text: str) -> SendOutcome:
        """Send ``text`` in private to an address that may be nobody's contact. It is the platform's own
        notice (:data:`SOURCE_SYSTEM`)."""
        if not text:
            return self._refused(tenant_id, address.recipient, _refusal("nothing_to_send"))
        return await self._send(tenant_id, address, text, source=SOURCE_SYSTEM)

    async def to_room(self, tenant_id: str, address: Address, text: str, *, answered: str = "",
                      mentions: "Sequence[Mention]" = (), mark_from: int = 0,
                      media: "Sequence[Any]" = (), audio: Optional[bytes] = None,
                      audio_format: str = "opus") -> SendOutcome:
        """Send ``text`` to a GROUP, on the group's own channel. ``answered`` is the person the text names,
        for the room's memory. ``mentions`` are the members it marks: ``prepare`` puts them in the text,
        looking for their names from ``mark_from`` on, and a notice whose marks could not be put is not
        sent. The room's memory gets the text without them."""
        return await self._send(tenant_id, address, text, source=SOURCE_SYSTEM, room=True,
                                answered=answered, mentions=mentions, mark_from=mark_from, media=media,
                                audio=audio, audio_format=audio_format)

    async def clip_to_room(self, tenant_id: str, address: Address, audio: bytes, audio_format: str, *,
                           history: str = "") -> SendOutcome:
        """Send a recorded clip to a GROUP. ``history`` is the line that stands for it in the room's long
        history: the clip itself is kept nowhere."""
        if not audio:
            return self._refused(tenant_id, address.recipient, _refusal("nothing_to_send"))
        return await self._send(tenant_id, address, "", source=SOURCE_SYSTEM, room=True, audio=audio,
                                audio_format=audio_format, history=history)

    async def send_poll(self, tenant_id: str, address: Address, *, question: str,
                        options: "Sequence[str]", multiple: bool = False, room: bool = False,
                        answered: str = "") -> SendOutcome:
        """Send a provider's own poll. ``outcome.answer`` is the channel's ``SendResult``, whose ids are
        what a vote is matched by (:mod:`cogno_gateway.polls`). ``room=True`` when the address is a group;
        otherwise a person was asked something, and ``on_told`` hears it."""
        choices = tuple(str(o) for o in (options or ()) if str(o))
        if len(choices) < 2:
            return self._refused(tenant_id, address.recipient, _refusal("poll_needs_options"))
        return await self._send(
            tenant_id, address, "", source=SOURCE_CONVERSATION, room=room is True, answered=answered,
            poll=Poll(question=str(question or ""), options=choices, multiple=multiple is True))

    def carries_media(self, tenant_id: str, address: Address) -> bool:
        """Would a file reach this address? The channel is the one the send would use, so a confirmation and
        the send cannot disagree. ``False`` when no channel answers."""
        reg, _ = self.channel_for(tenant_id, address)
        if reg is None:
            return False
        name = str(getattr(reg.channel, "name", "") or address.provider or "")
        return name.strip().lower() in self._media_channels

    # ── the one send ─────────────────────────────────────────────────────────────────────────────
    async def _send(self, tenant_id: str, address: Address, text: str, *, source: str,
                    room: bool = False, answered: str = "", mentions: "Sequence[Mention]" = (),
                    mark_from: int = 0, media: "Sequence[Any]" = (), audio: Optional[bytes] = None,
                    audio_format: str = "opus", history: str = "",
                    poll: Optional[Poll] = None) -> SendOutcome:
        to = address.recipient
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            return self._refused("", to, _refusal("no_tenant"))
        if not isinstance(to, str) or not to.strip():
            return self._refused(tenant_id, "", _refusal("no_recipient"))
        if audio and text:
            return self._refused(tenant_id, to, _refusal("audio_takes_no_text"))
        if not (text or media or audio or poll) and self._options.send_without_text is not True:
            return self._refused(tenant_id, to, _refusal("nothing_to_send"))
        kind = "poll" if poll else "audio" if audio else "media" if media else "text"

        rehearsal = self._rehearses(tenant_id)
        if rehearsal is None:
            return self._refused(tenant_id, to, _refusal("rehearsal_unknown"))
        if rehearsal:
            logger.info("event=notice_rehearsed tenant_sha=%s to_sha=%s provider=%s kind=%s chars=%d",
                        digest_of(self._digest, tenant_id), digest_of(self._digest, to),
                        word_of(address.provider), kind, len(text or ""))
            return SendOutcome(DeliveryState.REHEARSED, "rehearsal")

        reg, reason = self.channel_for(tenant_id, address)
        if reg is None:
            return self._refused(tenant_id, to, _refusal(reason))
        name = str(getattr(reg.channel, "name", "") or address.provider or "")
        sent_text, placed = text or "", []  # type: ignore[var-annotated]
        if mentions:
            try:
                if self._prepare is None:
                    raise LookupError("no prepare")
                sent_text, placed = self._prepare(reg.channel, sent_text, list(mentions), mark_from)
            except Exception as exc:  # noqa: BLE001 — a notice that cannot be marked is not sent
                return self._refused(tenant_id, to, _refusal("prepare_failed"), exc)

        # ``pace=False``: nothing here is a reply somebody is waiting for in parts.
        message = (OutboundMessage(poll=poll, pace=False) if poll else
                   OutboundMessage(audio=audio, audio_format=audio_format, pace=False) if audio else
                   OutboundMessage(text=sent_text, mentions=list(placed), media=list(media), pace=False))
        failure: Optional[Exception] = None
        answer: Any
        try:
            answer = await reg.channel.send(to, message)
        except Exception as exc:  # noqa: BLE001 — what became of the message is read off the exception
            answer = failure = exc
        state = state_of(answer, unlisted_is_refused=self._options.unlisted_is_refused)
        if state is not DeliveryState.SENT:
            reason = "refused" if state is DeliveryState.NOT_SENT else "in_doubt"
            outcome = self._refused(tenant_id, to, SendOutcome(state, reason, True, answer), failure)
        else:
            outcome = SendOutcome(state, "", True, answer)
            if room and self._on_sent is not None:
                await self._after("on_sent", tenant_id, self._on_sent, RoomSend(
                    tenant_id=tenant_id, room=to, channel=name, kind=kind, result=answer,
                    text=(text or "") if kind == "text" else "", answered=answered, history=history,
                    poll=poll))
            counted = self._on_usage is not None and await self._after(
                "on_usage", tenant_id, self._on_usage, Usage(tenant_id, to, kind, len(text or "")))
            logger.info("event=notice_sent tenant_sha=%s channel=%s kind=%s counted=%s",
                        digest_of(self._digest, tenant_id), word_of(name), kind, counted is True)
        await self._tell(tenant_id, address, reg, outcome, source=source, room=room)
        return outcome

    async def _tell(self, tenant_id: str, address: Address, reg: Any, outcome: SendOutcome, *,
                    source: str, room: bool) -> None:
        """A person may answer this next. A message that MAY have arrived may be answered too."""
        may_be_there = outcome.state is DeliveryState.SENT or (
            outcome.state is DeliveryState.UNKNOWN and self._options.tell_only_when_sent is not True)
        if room or self._on_told is None or not may_be_there or not said_outside_a_turn(source):
            return
        provider = (address.provider or str(getattr(reg, "provider", "") or "")
                    or str(getattr(reg.channel, "name", "") or ""))
        await self._after("on_told", tenant_id, self._on_told, tenant_id, address.recipient, provider)

    async def _after(self, hook: str, tenant_id: str, call: "Callable[..., Awaitable[Any]]",
                     *args: Any) -> Any:
        """What the host does with a message that already left. It cannot take it back, so it cannot fail
        it: the class of the error is logged, and the outcome stands."""
        try:
            return await call(*args)
        except Exception as exc:  # noqa: BLE001 — see above
            logger.warning("event=notice_hook_failed hook=%s tenant_sha=%s error=%s", hook,
                           digest_of(self._digest, tenant_id), type(exc).__name__)
            return None

    # ── which channel ────────────────────────────────────────────────────────────────────────────
    def _rehearses(self, tenant_id: str) -> Optional[bool]:
        """Is this a rehearsal company? ``None`` when nobody could tell, and then nothing is sent: a
        message of a rehearsal must not reach a real person."""
        if self._is_rehearsal is None:
            return False
        try:
            answer = self._is_rehearsal(tenant_id)
        except Exception:  # noqa: BLE001 — see above
            return None
        return answer if isinstance(answer, bool) else None

    def channel_for(self, tenant_id: str, address: Address) -> "tuple[Any, str]":
        """The registered channel a message to this address is sent on, or ``None`` and why
        (:data:`REASONS`). Never raises. For a host that asks the channel something about the address."""
        try:
            return self._find(tenant_id, address)
        except Exception:  # noqa: BLE001 — a registry that fails answers no channel
            return None, "registry_failed"

    def _find(self, tenant_id: str, address: Address) -> "tuple[Any, str]":
        if self._registry is None or not tenant_id:
            return None, "no_channel"
        loose = self._options.any_channel_of_the_company is True
        if address.channel_key:
            # The exact channel, or none. Another number of the same company is not this room's.
            get = getattr(self._registry, "get", None)
            reg = get(address.channel_key) if get is not None else None
            if reg is None or getattr(reg, "tenant_id", None) != tenant_id:
                return None, "stale_channel_key"
        elif address.provider:
            find = getattr(self._registry, "for_provider", None)
            if find is None:
                if self._options.first_channel_when_unknown is not True:
                    return None, "no_channel"
                reg = self._registry.for_tenant(tenant_id)
            else:
                reg = find(tenant_id, address.provider)
            if reg is not None and not loose:
                if getattr(reg, "tenant_id", None) != tenant_id:
                    return None, "other_company"
                lives = str(getattr(reg.channel, "name", "") or getattr(reg, "provider", "") or "")
                if self._family(lives) != self._family(address.provider):
                    return None, "other_family"
        elif self._options.first_channel_when_unknown is True:
            reg = self._registry.for_tenant(tenant_id)
            if reg is not None and not loose and getattr(reg, "tenant_id", None) != tenant_id:
                return None, "other_company"
        else:
            return None, "no_provider"
        if reg is None:
            return None, "no_channel"
        if str(getattr(reg.channel, "name", "") or "").strip().lower() in self._pushless:
            return None, "no_push"
        return reg, ""

    def _refused(self, tenant_id: str, to: Any, outcome: SendOutcome,
                 exc: Optional[BaseException] = None) -> SendOutcome:
        """One line for a message that did not go out, or may not have."""
        logger.warning("event=notice_not_sent tenant_sha=%s to_sha=%s state=%s reason=%s error=%s",
                       digest_of(self._digest, tenant_id), digest_of(self._digest, to),
                       outcome.state.value, outcome.reason, type(exc).__name__ if exc else "none")
        return outcome
