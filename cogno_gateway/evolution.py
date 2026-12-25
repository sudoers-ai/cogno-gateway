"""
cogno_gateway.evolution — the WhatsApp channel via the Evolution API.

Ported clean-room from the parent ``cogno.gateways.whatsapp`` (Evolution API),
async + decoupled from FastAPI/DB/feedback. Evolution is an **unofficial**
WhatsApp gateway (Baileys/QR) — free, full-featured, ban-risk accepted; good for
dev/testing. The official, compliant alternative is ``WhatsAppCloudChannel``
(``cogno_gateway.cloud``), which satisfies the same ``Channel`` port — the host
picks the provider per tenant.

Host injects per-tenant Evolution creds via ``ChannelConfig``: ``base_url``
(instance URL), ``token`` (apikey), ``instance`` (instance name), ``secret``
(webhook secret).
"""

from __future__ import annotations

import base64
import hmac
import logging
import math
import re
import unicodedata
from typing import Mapping, Optional

import httpx

from cogno_gateway.chunker import split_message
from cogno_gateway.credential import header_credential
from cogno_gateway.failure import CALL_ERRORS, failure_detail, failure_status, without_text
from cogno_gateway.markup import log_outbound_markup, to_channel_markup
from cogno_gateway.net import build_async_client
from cogno_gateway.pacing import resolve as resolve_pacing, send_paced
from cogno_gateway.retry import post_with_retry
from cogno_gateway.ports import GatewayError
from cogno_gateway.types import (
    ANIMATION_UNSUPPORTED,
    AnimationRef,
    animation_kind,
    MAX_MENTIONS,
    ButtonReply,
    ChannelConfig,
    GroupJoin,
    InboundMessage,
    JoinedMember,
    MediaRef,
    Mention,
    MessageKind,
    OutboundMessage,
    OwnMessage,
    PollVote,
    PresenceEvent,
    Reaction,
    SendResult,
    image_mime,
)

logger = logging.getLogger("cogno_gateway.evolution")

_MEDIA_TYPES = {
    "imageMessage": MessageKind.IMAGE,
    "audioMessage": MessageKind.AUDIO,
    "videoMessage": MessageKind.VIDEO,
    "documentMessage": MessageKind.DOCUMENT,
    "stickerMessage": MessageKind.STICKER,
}

# The typing presence (``send_typing``) is ephemeral and best-effort: a short timeout so it never
# holds up the turn it runs beside, and no retry (a lost one is refreshed seconds later).
_TYPING_TIMEOUT_SECONDS = 5.0

# Evolution v2.3.7's ``/chat/sendPresence`` REQUIRES a ``delay`` (ms): without it the request is
# rejected 400 and no indicator shows. On receipt Evolution sends ``composing`` immediately, waits
# ``delay`` ms, then sends ``paused`` — and the HTTP response only returns AFTER those ``delay`` ms.
# So ``delay`` must stay strictly below the read timeout, or the happy path read-times-out and is
# misread as a transport failure (``False`` → the host keepalive stops). We take 4000 ms: it is
# ``_TYPING_TIMEOUT_SECONDS * 1000`` (= 5000) minus a 1000 ms round-trip/handler margin, so a
# healthy call returns around the 4 s mark, comfortably inside the 5 s read timeout. This makes the
# indicator APPEAR for ~4 s per refresh; true CONTINUITY across the host's keepalive gap is a
# separate tuning decision (see the module's send_typing docstring / the timing analysis).
_TYPING_PRESENCE_DELAY_MS = 4000


def _str(value: object) -> str:
    """A string field read defensively: the value when it is a ``str``, else ``""``. A malformed
    payload (a number, ``null``, a list, a dict) never becomes a non-string ``text``/``mime``/… and
    never raises — the provider re-delivers a webhook that answers ``5xx``, so a parse must not
    throw on a shape it did not expect."""
    return value if isinstance(value, str) else ""


# The extension a document name gets from its MIME. A closed table rather than ``mimetypes``: that
# module also reads the machine's own files, so the same document would be named differently on two
# hosts, and older Pythons know no OOXML type.
_DOCUMENT_EXTENSIONS = {
    "application/pdf": ".pdf",
    "application/msword": ".doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.ms-excel": ".xls",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.ms-powerpoint": ".ppt",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "application/zip": ".zip",
    "text/csv": ".csv",
    "text/plain": ".txt",
    "image/webp": ".webp",
    "video/mp4": ".mp4",
}
# A trailing ``.ext`` with at least one letter, so the ``.2`` of a "v1.2" is not taken for one.
_HAS_EXTENSION = re.compile(r"\.(?=[0-9]*[A-Za-z])[A-Za-z0-9]{1,8}\Z")

_MAX_FILE_NAME = 120
_NAME_EDGES = " .\u00a0"  # tabs and line breaks are control characters, already gone by then
# Marks that reorder what is displayed, and so can disguise an extension.
_BIDI_CONTROLS = frozenset("\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")


def _clean_file_name(name: str) -> tuple[str, str]:
    """A file name somebody else may have written, as a safe ``(stem, extension)``.

    Only the last path segment survives (``/`` and ``\\``), without control characters, line
    separators, lone surrogates (not encodable) or bidirectional marks, without spaces or dots at
    its edges, and at most ``_MAX_FILE_NAME`` long, extension included. ``("", "")`` when nothing
    but an extension is left. An ordinary name, accents and inner spaces included, is unchanged."""
    last = re.split(r"[/\\]", name)[-1]
    last = "".join(c for c in last if c not in _BIDI_CONTROLS
                   and unicodedata.category(c) not in ("Cc", "Cs", "Zl", "Zp")).rstrip(_NAME_EDGES)
    found = _HAS_EXTENSION.search(last)
    stem, extension = (last[:found.start()], found.group()) if found else (last, "")
    stem = stem.lstrip(_NAME_EDGES)[:_MAX_FILE_NAME - len(extension)]
    return (stem, extension) if stem else ("", "")


def _document_name(media: MediaRef) -> str:
    """The ``fileName`` of an outbound document: the host's own, cleaned by
    :func:`_clean_file_name`, else a default for its type.

    Evolution 2.3.7 names a document that comes without one after a fragment of the media URL, and
    reads its MIME type from the NAME's extension alone, so a name with no extension is delivered
    with an invalid type. Hence the result always ends in one: the name's own when it has it, else
    the one of the MIME, else the one the URL shows, else ``.bin`` (a valid, generic type)."""
    stem, extension = _clean_file_name(media.filename or "")
    if extension:
        return stem + extension
    extension = _DOCUMENT_EXTENSIONS.get((media.mime or "").split(";", 1)[0].strip().lower(), "")
    if not extension:
        path = (media.url or media.ref).split("?", 1)[0].split("#", 1)[0].lower()
        extension = next((e for e in _DOCUMENT_EXTENSIONS.values() if path.endswith(e)), ".bin")
    return (stem or "documento")[:_MAX_FILE_NAME - len(extension)].rstrip(_NAME_EDGES) + extension


def _sticker_fields(media: AnimationRef) -> Optional[dict]:
    """The ``sendSticker`` fields that make an animation MOVE, or ``None`` when this server
    would deliver a still picture (or nothing) instead.

    Evolution 2.3.7 converts what it is given to WebP and keeps the frames only when the TEXT of
    ``sticker`` contains ``.gif`` or ``.webp``. An address has it; base64 never does, so bytes go
    ready-made, as an animated WebP, with ``notConvertSticker``, which forwards them untouched. GIF
    bytes are therefore refused: the server would flatten them to the first frame."""
    kind = animation_kind(media)
    if media.data:
        if kind != "webp":
            return None
        return {"sticker": base64.b64encode(media.data).decode("ascii"), "notConvertSticker": True}
    return {"sticker": media.url} if kind in ("gif", "webp") else None


def _jid_user(jid: str) -> str:
    """The user part of a JID — the digits before ``@``, with any ``:device`` suffix dropped — so a
    chat can be compared with the account's own number regardless of the device marker."""
    return jid.split("@", 1)[0].split(":", 1)[0]


def _epoch_seconds(value: object) -> int:
    """``messageTimestamp`` as whole UNIX **seconds**, or ``0`` when absent or unreadable. Baileys
    reports the send time in seconds (not milliseconds); the provider may send it as an int or a
    numeric string. A ``bool``, a float's fraction, a non-numeric string, a list or ``null`` is
    ``0`` (unknown) — by this field's contract ``0`` means "no time given", never the epoch."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value if value >= 0 else 0
    if isinstance(value, float):
        return int(value) if math.isfinite(value) and value >= 0 else 0
    if isinstance(value, str) and value.strip().isdecimal():
        return int(value.strip())
    return 0


def _whatsapp_mention_digits(user_id: str) -> str:
    """The digit string WhatsApp @-mentions ``user_id`` by, or ``""`` when it cannot be mentioned.

    A phone JID (``<digits>@s.whatsapp.net``) or a bare number yields its local digits; a LID
    (``<digits>@lid``) — or any non-numeric local part — yields ``""``. WhatsApp identifies a mention
    by the member's id, and this Evolution/Baileys version does not reliably carry a LID through an
    OUTBOUND mention (the send path does not translate ``@lid`` → phone JID, and a send addressed by
    a raw LID can be rejected), so a LID is never mentioned: its token falls back to the label and
    the id is left out of ``mentioned``. The member's PHONE JID is what the parser already exposes as
    a group message's ``author`` (``key.participantAlt``) — the id a host mentions them by."""
    jid = (user_id or "").strip()
    if not jid or jid.endswith("@lid"):
        return ""
    local = jid.split("@", 1)[0]
    return local if local.isdigit() else ""


def _phone_jid(value: object) -> str:
    """``value`` when it is a phone JID (``<phone>@s.whatsapp.net``), else ``""``.

    The ONE normalization a routable WhatsApp identity passes: the author of a group message
    (``key.participantAlt``) and a joined participant share it. An id routes ONLY as a phone JID; a
    LID (``<lid>@lid``), a bare number, a ``dict``/``list``, ``None`` — anything that is not a string
    ending in ``@s.whatsapp.net`` — is not routable and yields ``""``."""
    return value if isinstance(value, str) and value.endswith("@s.whatsapp.net") else ""


class EvolutionChannel:
    name = "whatsapp"

    def __init__(self, config: ChannelConfig) -> None:
        if not (config.base_url and config.token and config.instance):
            raise GatewayError(
                "EvolutionChannel requires config.base_url, config.token (apikey) and config.instance")
        self._cfg = config
        self._base = config.base_url.rstrip("/")
        self._instance = config.instance
        if not config.secret:
            if config.secret_required(default=True):
                logger.warning(
                    "channel=whatsapp event=verify_fail_closed reason=no_secret_configured — "
                    "inbound is REJECTED by default without a webhook secret; configure one, "
                    "or pass require_secret=False to accept unverified inbound (dev/demo only)")
            else:
                logger.warning("channel=whatsapp event=verify_open reason=no_secret_configured")

    def _headers(self) -> dict:
        """The headers every call carries. Raises ``CredentialError`` when a header cannot carry the key."""
        return {"apikey": header_credential(self._cfg.token), "Content-Type": "application/json"}

    # ── verify ────────────────────────────────────────────────────────
    def verify(self, *, headers: Mapping[str, str], body: bytes) -> bool:
        if not self._cfg.secret:
            if self._cfg.secret_required(default=True):   # production: no secret → reject forged deliveries
                logger.warning("channel=whatsapp event=verify_denied reason=secret_required — "
                               "configure a webhook secret, or pass require_secret=False to "
                               "accept unverified inbound (dev/demo only)")
                return False
            return True
        got = headers.get("apikey") or headers.get("authorization") or ""
        ok = hmac.compare_digest(got.encode(), self._cfg.secret.encode())
        if not ok:
            logger.warning("channel=whatsapp event=verify_failed reason=invalid_apikey")
        return ok

    # ── parse presence (Evolution 'presence.update') ──────────────────
    def parse_presence(self, payload: dict) -> Optional[PresenceEvent]:
        """``presence.update`` → :class:`PresenceEvent`, else ``None``.

        A SIBLING of :meth:`parse_inbound`, not a branch of it: presence is not a message, so
        letting it through the message parser would give it a turn, a dedup claim and a place
        in history that it must never have. ``parse_inbound`` keeps returning ``None`` here,
        and its test pinning that stays true.

        The payload nests the state under ``data.presences[jid].lastKnownPresence`` (Baileys
        shape). The jid is read from the map's own key rather than from ``data.id`` because a
        group payload carries several, and we take only the one matching ``data.id`` — a group
        presence must not move a 1:1 deadline. Groups are ignored entirely, exactly as
        :meth:`parse_inbound` ignores ``@g.us``.

        Requires the host to subscribe ``PRESENCE_UPDATE`` on the webhook; without it this
        method is simply never called, which is a supported state, not a failure.
        """
        if payload.get("event") != "presence.update":
            return None
        data = payload.get("data", {}) or {}
        sender = str(data.get("id", "") or "")
        if not sender or sender.endswith("@g.us"):
            return None
        presences = data.get("presences", {}) or {}
        entry = presences.get(sender)
        if not isinstance(entry, dict):
            # Some builds key the map by a normalised jid; fall back to the sole entry when
            # there is exactly one, and give up rather than guess when there are several.
            values = [v for v in presences.values() if isinstance(v, dict)]
            if len(values) != 1:
                return None
            entry = values[0]
        state = str(entry.get("lastKnownPresence", "") or "").strip().lower()
        if not state:
            return None
        return PresenceEvent(channel=self.name, sender=sender, state=state)

    # ── parse own message (Evolution 'messages.upsert' with key.fromMe) ──
    def parse_own_message(self, payload: dict) -> Optional[OwnMessage]:
        """A ``fromMe`` ``messages.upsert`` → :class:`OwnMessage`, else ``None``.

        A SIBLING of :meth:`parse_inbound`, which keeps dropping ``fromMe`` (``return None``
        below, with its pinned test). This door reads exactly the message ``parse_inbound``
        refuses — a message THIS account sent from another device — and surfaces only the kinds
        that mean a person is answering in a 1:1 conversation. See :class:`OwnMessage`.

        Returns ``None`` for everything that does NOT say "the team is answering here": a
        non-``fromMe`` message (that is ``parse_inbound``'s), a group (``@g.us``), a status
        broadcast, a broadcast list (``@broadcast``), a channel (``@newsletter``) or any jid with no
        routable server, a reaction, an edit or delete (``protocolMessage``), a poll vote
        (``pollUpdateMessage``), a note to self (the chat IS the account's own number), and an
        upsert with nothing a person "said" (an empty or ``"unknown"`` ``messageType``, i.e. a
        ``messageContextInfo``-only payload). Only a chat addressed by ``@s.whatsapp.net`` or
        ``@lid`` survives; a ``@lid`` 1:1 chat is KEPT — the host maps the lid to the stored phone
        and decides from there; the pure parser does not resolve it.

        Every field is read defensively (a re-delivered malformed webhook must never raise, or the
        provider re-posts the ``5xx`` up to ten times). The text and media are read the same way
        :meth:`parse_inbound` reads them; any other real content — a created poll included —
        surfaces as :attr:`MessageKind.UNKNOWN`, which still means the team is active.
        """
        if not isinstance(payload, dict) or payload.get("event") != "messages.upsert":
            return None
        data = payload.get("data")
        if not isinstance(data, dict):
            return None
        key = data.get("key")
        if not isinstance(key, dict) or key.get("fromMe") is not True:
            return None  # a message from the other side — that is parse_inbound's door
        sender = key.get("remoteJid")
        if not isinstance(sender, str) or not sender.endswith(("@s.whatsapp.net", "@lid")):
            return None  # not a 1:1 person chat: group, status, broadcast list, channel, no server
        own = payload.get("sender")  # the envelope carries this account's own number
        if isinstance(own, str) and own and _jid_user(sender) == _jid_user(own):
            return None  # a note to self: the conversation IS the account's own number
        msg = data.get("message")
        msg = msg if isinstance(msg, dict) else {}
        if "reactionMessage" in msg or "pollUpdateMessage" in msg or "protocolMessage" in msg:
            return None  # a reaction, a poll vote, or an edit/delete — none of them pause
        message_id = _str(key.get("id"))
        source = _str(data.get("source"))
        msg_type = _str(data.get("messageType"))
        timestamp = _epoch_seconds(data.get("messageTimestamp"))

        def mk(kind: MessageKind, *, text: str = "",
               media: Optional[MediaRef] = None) -> OwnMessage:
            return OwnMessage(channel=self.name, sender=sender, message_id=message_id,
                              kind=kind, text=text, media=media, source=source,
                              timestamp=timestamp)

        if msg_type == "conversation":
            return mk(MessageKind.TEXT, text=_str(msg.get("conversation")))
        if msg_type == "extendedTextMessage":
            ext = msg.get("extendedTextMessage")
            return mk(MessageKind.TEXT, text=_str(ext.get("text")) if isinstance(ext, dict) else "")
        if msg_type in _MEDIA_TYPES:
            sub = msg.get(msg_type)
            sub = sub if isinstance(sub, dict) else {}
            return mk(_MEDIA_TYPES[msg_type], text=_str(sub.get("caption")),
                      media=MediaRef(ref=message_id, mime=_str(sub.get("mimetype")),
                                     url=_str(sub.get("url")),
                                     filename=_str(sub.get("fileName"))))
        if msg_type in ("", "unknown"):
            return None  # nothing a person "said" (a messageContextInfo-only upsert)
        return mk(MessageKind.UNKNOWN)

    # ── parse inbound (Evolution 'messages.upsert') ───────────────────
    def parse_inbound(self, payload: dict) -> Optional[InboundMessage]:
        event = payload.get("event")
        if event == "group-participants.update":
            return self._parse_group_join(payload)
        if event != "messages.upsert":
            return None
        data = payload.get("data", {}) or {}
        key = data.get("key", {}) or {}
        if key.get("fromMe", False):
            return None  # our own echo
        sender = str(key.get("remoteJid", ""))
        is_group = sender.endswith("@g.us")
        if is_group and not self._cfg.accept_groups:
            return None  # groups OFF (the default): drop at parse, exactly as before 0.1.x
        group_conversation_id = ""
        group_author = ""
        group_author_raw = ""
        reply_to_message_id = ""
        group_mentioned_ids: tuple[str, ...] = ()
        if is_group:
            # The AUTHOR. `key.participant` is ALWAYS `<lid>@lid` (addressingMode="lid"); the
            # routable phone is the bridge `key.participantAlt = <phone>@s.whatsapp.net`. Invariant
            # (a): the author comes ONLY from a phone JID — no `participantAlt`, an `@lid`, or any
            # other host → SILENCE. The `@lid` is never promoted (there is no `@lid`→phone bridge to
            # resolve it with); a registered member's phone JID resolves on the host with no change
            # there (`channels._wa_same` already collapses it to the stored contact).
            group_author = _phone_jid(key.get("participantAlt"))
            if not group_author:
                return None
            # The RAW participant exactly as it arrived (`<lid>@lid` under addressingMode="lid").
            # It does NOT route and is never the identity — that is `author` (the phone JID above) —
            # but a reaction/quote key must repeat the original message's key as it came, so expose
            # it for that single use (`author_raw`).
            group_author_raw = str(key.get("participant", "") or "")
            # Invariant (b): a group message ALWAYS leaves with `conversation_id` set (== sender ==
            # the room), so a host can never read it as a 1:1 and answer the room as a person.
            group_conversation_id = sender
            # The reply (additive, PURE): expose the QUOTED id. `contextInfo` is a TOP-LEVEL
            # sibling of `message` (`data.contextInfo`) — null on a plain message, carrying
            # `stanzaId` on a reply — read independently of `messageType`. The parser only exposes
            # the id; the HOST decides `reply_to_bot` against the room's buffer (`bot:<id>` lines).
            # `mentions_bot` is deliberately NOT set: a WhatsApp mention is by the bot's own LID,
            # which the PURE parser does not know. The parser only EXPOSES the mentioned LIDs
            # (`contextInfo.mentionedJid`, additive) in `mentioned_ids`, verbatim; the HOST decides
            # `mentions_bot` by matching them against the room's stored `bot_lid`.
            ctx = data.get("contextInfo")
            if isinstance(ctx, dict):
                reply_to_message_id = str(ctx.get("stanzaId", "") or "")
                mentioned = ctx.get("mentionedJid")
                if isinstance(mentioned, list):
                    group_mentioned_ids = tuple(str(j) for j in mentioned if j)
        message_id = str(key.get("id", ""))
        msg = data.get("message", {}) or {}
        msg_type = data.get("messageType", "")

        def mk(kind: MessageKind, *, text: str = "", media: Optional[MediaRef] = None,
               reaction: Optional[Reaction] = None,
               selection: Optional[ButtonReply] = None,
               poll_vote: Optional[PollVote] = None) -> InboundMessage:
            return InboundMessage(channel=self.name, sender=sender, kind=kind,
                                  message_id=message_id, text=text, media=media,
                                  reaction=reaction, selection=selection, raw=data,
                                  conversation_id=group_conversation_id, author=group_author,
                                  author_raw=group_author_raw,
                                  reply_to_message_id=reply_to_message_id,
                                  mentioned_ids=group_mentioned_ids, poll_vote=poll_vote)

        if "reactionMessage" in msg:
            rm = msg["reactionMessage"]
            return mk(MessageKind.REACTION,
                      reaction=Reaction(emoji=rm.get("text", ""),
                                        target_message_id=str(rm.get("key", {}).get("id", ""))))
        if "pollUpdateMessage" in msg:
            # A vote on a poll THIS bot sent. Evolution 2.3.7 (Baileys 7.0.0-rc.9) delivers it
            # DECRYPTED in `messages.upsert`: it fetches the creating message (saved via
            # `DATABASE_SAVE_DATA_NEW_MESSAGE`), lifts the secret, and writes the option NAMES in
            # clear. The creating message's id is `pollUpdateMessage.pollCreationMessageKey.id`
            # (the key a host looks the poll up by); the chosen names are
            # `pollUpdateMessage.vote.selectedOptions`. A non-empty list of name strings becomes
            # the `selected` tuple; anything else — an empty list, a missing `vote`, no names —
            # is `selected=None`, i.e. UNREAD (an empty vote is ambiguous: a withdrawal or a failed
            # decryption, and never an abstention). The id the poll was CREATED with is what the
            # host matches; `""` when the creating key is absent.
            pu = msg["pollUpdateMessage"] or {}
            creation_key = pu.get("pollCreationMessageKey", {}) or {}
            poll_message_id = str(creation_key.get("id", "") or "")
            vote = pu.get("vote") or {}
            chosen = vote.get("selectedOptions")
            selected: Optional[tuple[str, ...]] = None
            if isinstance(chosen, list):
                names = tuple(str(o) for o in chosen if isinstance(o, str) and o)
                selected = names or None
            return mk(MessageKind.POLL_VOTE,
                      poll_vote=PollVote(poll_message_id=poll_message_id, selected=selected))
        if "buttonsResponseMessage" in msg:
            br = msg["buttonsResponseMessage"]
            return mk(MessageKind.INTERACTIVE, text=br.get("selectedDisplayText", ""),
                      selection=ButtonReply(id=str(br.get("selectedButtonId", "")),
                                            title=br.get("selectedDisplayText", "")))
        if "listResponseMessage" in msg:
            lr = msg["listResponseMessage"]
            row = lr.get("singleSelectReply", {}) or {}
            return mk(MessageKind.INTERACTIVE, text=lr.get("title", ""),
                      selection=ButtonReply(id=str(row.get("selectedRowId", "")),
                                            title=lr.get("title", "")))
        if msg_type == "conversation":
            return mk(MessageKind.TEXT, text=msg.get("conversation", ""))
        if msg_type == "extendedTextMessage":
            return mk(MessageKind.TEXT, text=msg.get("extendedTextMessage", {}).get("text", ""))
        if msg_type in _MEDIA_TYPES:
            sub = msg.get(msg_type, {}) or {}
            return mk(_MEDIA_TYPES[msg_type], text=sub.get("caption", ""),
                      media=MediaRef(ref=message_id, mime=sub.get("mimetype", ""),
                                     url=sub.get("url", ""),
                                     filename=_str(sub.get("fileName"))))
        return mk(MessageKind.UNKNOWN)

    # ── group chats (0.1.28): members joined a room ───────────────────────────────────
    def _parse_group_join(self, payload: dict) -> Optional[InboundMessage]:
        """Evolution's ``group-participants.update`` (Baileys) → a ``MessageKind.GROUP_JOIN`` when
        ``action == "add"``; ``remove``/``promote``/``demote`` are not a join and drop. ``data.id``
        is the group JID (``…@g.us``) and ``data.participants`` the JIDs that joined — each a
        :class:`JoinedMember` with an empty ``name`` (this event carries no display name).

        A participant arrives as a bare JID string (kept as-is) OR, in this server version, as an
        OBJECT (``{"id": "<lid>@lid", "phoneNumber": "<phone>@s.whatsapp.net", …}``); an object
        yields the first of ``phoneNumber`` and ``id`` that is a phone JID (via :func:`_phone_jid`,
        the SAME rule the group author passes), never its ``repr``. An object with only a ``@lid``
        address, or any other item (a list, a number, ``None``), is dropped; if nothing routable is
        left the event is not a join (``None``).

        The webhook delivers this ONLY when the host subscribes to ``GROUP_PARTICIPANTS_UPDATE``, and
        drops with the group switch off, exactly as every other group shape. Unlike Telegram, the
        pure parser cannot know the bot's OWN JID (the same limit as ``mentions_bot``), so the bot's
        own arrival is surfaced too and the HOST drops its own id by its own phone JID. No ``raw`` is
        attached — the event carries only the room and the joined members, never who added them."""
        if not self._cfg.accept_groups:
            return None  # groups OFF (the default): drop at parse, as every other group shape
        data = payload.get("data", {}) or {}
        if not isinstance(data, dict) or data.get("action") != "add":
            return None
        group = str(data.get("id", "") or "")
        if not group.endswith("@g.us"):
            return None
        participants = data.get("participants")
        if not isinstance(participants, list):
            return None
        members: list[JoinedMember] = []
        for p in participants:
            if isinstance(p, str):
                if p:  # a bare JID string, kept exactly as it arrived
                    members.append(JoinedMember(user_id=p))
            elif isinstance(p, dict):
                # An object: the first of `phoneNumber`/`id` that is a phone JID (the group author's
                # rule); `@lid`-only is not routable and drops. NEVER the dict's `repr`.
                jid = _phone_jid(p.get("phoneNumber")) or _phone_jid(p.get("id"))
                if jid:
                    members.append(JoinedMember(user_id=jid))
            # anything else (a list, a number, None) is not a participant and drops
        if not members:
            return None
        return InboundMessage(
            channel=self.name, sender=group, kind=MessageKind.GROUP_JOIN,
            conversation_id=group, group_join=GroupJoin(members=tuple(members)))

    # ── fetch media (getBase64FromMediaMessage) ───────────────────────
    async def fetch_media(self, ref: MediaRef) -> bytes:
        url = f"{self._base}/chat/getBase64FromMediaMessage/{self._instance}"
        try:
            async with build_async_client(self._cfg) as client:
                r = await client.post(url, headers=self._headers(),
                                      json={"message": {"key": {"id": ref.ref}}})
                r.raise_for_status()
                b64 = r.json().get("base64", "")
                if not b64:
                    raise GatewayError(f"Evolution returned no base64 for message {ref.ref!r}")
                return base64.b64decode(b64)
        except CALL_ERRORS as exc:
            failed = without_text(exc)
        raise failed

    # ── group info: own owner candidates + members + the room's subject (one findGroupInfos read) ──
    async def group_info(
        self, group_jid: str, *, timeout: float = 3.0
    ) -> "tuple[tuple[str, ...], tuple[tuple[str, str], ...], str]":
        """This instance's ``ownerJid`` CANDIDATES, a room's members, and the room's ``subject``
        (its name), for the host to pick the bot's own LID, decide a WhatsApp @mention, and name a
        room that has none yet. Two reads, no retry, a short timeout: a host asks it beside a room's
        registration, NEVER on a turn. No extra network call over :meth:`group_participants` — the
        SAME ``findGroupInfos`` read carries ``subject`` already.

        1. ``GET /instance/fetchInstances?instanceName=<instance>`` → a LIST of FLAT items
           (measured 2026-11-12). The ``ownerJid`` of EVERY item whose ``name == self._instance``
           is returned, as a tuple — our own filter, since the server's ``?instanceName=`` was not
           proved to narrow. The host applies «exactly one, or nothing» (0 or more than 1 is
           ambiguous and never guessed; never the first of several). The item also carries
           ``token`` (a secret) and ``number`` (a line): neither is ever read, returned or logged —
           only ``name`` and ``ownerJid`` are.
        2. ``GET /group/findGroupInfos/{instance}?groupJid=<group>`` → ONE flat object with
           ``subject`` (the room's name) and
           ``participants: [{"id": "<lid>@lid", "phoneNumber": "<phone>@s.whatsapp.net", …}]``
           (measured 2026-11-13). The members are returned as ``(id, phoneNumber)`` pairs,
           verbatim; ``subject`` is returned as a string for the host to VALIDATE before it ever
           becomes a name. ``subject`` is THIRD-PARTY text: it is never read for any decision here
           and NEVER logged.

        Any failure (non-2xx, unreadable, timeout) → ``((), (), "")``: the host then stores no
        ``bot_lid``, a mention never fires and no name is taken — the room is deaf and the host says
        so, never a guessed LID. The owner/member matching, the ``bot_lid`` choice and the name
        decision are the host's PURE functions; this method only reads."""
        try:
            async with build_async_client(self._cfg, timeout=timeout) as client:
                fi = await client.get(
                    f"{self._base}/instance/fetchInstances",
                    headers=self._headers(), params={"instanceName": self._instance})
                gp = await client.get(
                    f"{self._base}/group/findGroupInfos/{self._instance}",
                    headers=self._headers(), params={"groupJid": group_jid})
        except Exception as exc:  # noqa: BLE001 — a read that cannot complete is unknown, not a crash
            logger.warning("channel=whatsapp event=group_participants_failed error=%s",
                           type(exc).__name__)
            return (), (), ""
        return self._own_owner_jids(fi), self._members_of(gp), self._subject_of(gp)

    async def group_participants(
        self, group_jid: str, *, timeout: float = 3.0
    ) -> "tuple[tuple[str, ...], tuple[tuple[str, str], ...]]":
        """This instance's ``ownerJid`` CANDIDATES and a room's members — a WRAPPER over
        :meth:`group_info` that DROPS the room's ``subject``, kept so an older host that reads only
        ``(owners, members)`` keeps working. A newer host calls :meth:`group_info` and also learns
        the subject, from the SAME read."""
        owners, members, _subject = await self.group_info(group_jid, timeout=timeout)
        return owners, members

    def _own_owner_jids(self, resp: "httpx.Response") -> "tuple[str, ...]":
        """The ``ownerJid`` of EVERY fetchInstances item whose ``name == self._instance`` (our own
        filter). The body is a LIST of flat items (measured); a nested ``{instance: {…}}`` item is
        tolerated too. ``token``/``number`` are never read. The «exactly one, or nothing» rule is
        the host's — it needs the count to tell 0 (no match) from >1 (ambiguous)."""
        if resp.status_code // 100 != 2:
            return ()
        try:
            body = resp.json()
        except Exception:  # noqa: BLE001 — unreadable body → nothing
            return ()
        items = body if isinstance(body, list) else [body]
        owners: list[str] = []
        for it in items:
            if not isinstance(it, dict):
                continue
            nested = it.get("instance")
            inner = nested if isinstance(nested, dict) else it
            name = str(inner.get("name", inner.get("instanceName", "")) or "")
            if name == self._instance:
                owners.append(str(inner.get("ownerJid", "") or ""))
        return tuple(owners)

    @staticmethod
    def _members_of(resp: "httpx.Response") -> "tuple[tuple[str, str], ...]":
        """``(id, phoneNumber)`` for each participant, verbatim; ``()`` on any non-2xx / unreadable
        / shapeless body."""
        if resp.status_code // 100 != 2:
            return ()
        try:
            body = resp.json()
        except Exception:  # noqa: BLE001
            return ()
        parts = body.get("participants") if isinstance(body, dict) else body
        if not isinstance(parts, list):
            return ()
        return tuple((str(p.get("id", "") or ""), str(p.get("phoneNumber", "") or ""))
                     for p in parts if isinstance(p, dict))

    @staticmethod
    def _subject_of(resp: "httpx.Response") -> str:
        """The room's ``subject`` (its name) from the ``findGroupInfos`` body, verbatim — ``""`` on
        any non-2xx / unreadable / shapeless body or absent field. THIRD-PARTY text: it is returned
        for the host to validate, never read for a decision here and never logged."""
        if resp.status_code // 100 != 2:
            return ""
        try:
            body = resp.json()
        except Exception:  # noqa: BLE001 — unreadable body → no subject
            return ""
        if not isinstance(body, dict):
            return ""
        return str(body.get("subject", "") or "")

    async def _post(self, client: "httpx.AsyncClient", url: str, **kwargs):
        """One send POST, retried only on the write-safe failures (see cogno_gateway.retry):
        a connection failure, a 429 or a 502/503/504 — never a read timeout, which could
        duplicate a message Evolution already accepted."""
        return await post_with_retry("whatsapp", client, url, **kwargs)

    async def send_typing(self, recipient: str, *, recording: bool = False) -> bool:
        """The "typing…" presence (``/chat/sendPresence`` with ``"composing"``). One POST, NO
        retry (unlike :meth:`send`), a short timeout: it is ephemeral and best-effort, and a
        turn's keepalive refreshes it every few seconds. ``recording`` sends ``"recording"``
        instead — a voice note on its way. ``number`` is derived exactly as :meth:`send` does
        (a hidden-phone ``@lid`` sender keeps its full JID). The ``delay`` (``_TYPING_PRESENCE_DELAY_MS``)
        is REQUIRED by Evolution v2.3.7's schema — omitting it is rejected 400. A 4xx/5xx is logged
        (``event=typing_failed status=<int>``, no body/number) and reported as ``False``; any
        transport failure is swallowed and reported as ``False`` too (WARNING, the exception class
        only): a typing indicator must never raise into the turn running behind it."""
        number = recipient if recipient.endswith("@lid") else recipient.split("@", 1)[0]
        presence = "recording" if recording else "composing"
        try:
            async with build_async_client(self._cfg,
                                          timeout=_TYPING_TIMEOUT_SECONDS) as client:
                resp = await client.post(
                    f"{self._base}/chat/sendPresence/{self._instance}",
                    headers=self._headers(),
                    json={"number": number, "presence": presence,
                          "delay": _TYPING_PRESENCE_DELAY_MS})
            if resp.status_code >= 400:
                logger.warning("channel=whatsapp event=typing_failed status=%d", resp.status_code)
                return False
            return True
        except CALL_ERRORS as exc:
            logger.warning("channel=whatsapp event=typing_failed error=%s", type(exc).__name__)
            return False

    def mention_token(self, user_id: str, label: str = "") -> str:
        """How a WhatsApp @-mention of ``user_id`` appears in the text: ``"@" + <id digits>`` for a
        mentionable id (a phone JID or bare number), which WhatsApp renders on each member's phone as
        the contact's own name. A LID cannot be mentioned here (see ``_whatsapp_mention_digits``), so
        its token is the plain ``label`` and no notification is sent. The host composes the text with
        this; the gateway never writes the ``@`` by hand."""
        digits = _whatsapp_mention_digits(user_id)
        return "@" + digits if digits else label

    def _pacing_for(self, recipient: str, message: OutboundMessage):
        """The chunk pacing for THIS send, or ``None`` to send every chunk at once. A WhatsApp group
        JID ends in ``@g.us``; anything else (a phone JID or a hidden-phone ``@lid``) is a 1:1 chat,
        so "private" is simply "not a group JID" (``cogno_gateway.pacing.resolve``)."""
        return resolve_pacing(self._cfg.chunk_pacing,
                              is_private=not recipient.endswith("@g.us"), pace=message.pace)

    @staticmethod
    def _mentioned_in(chunk: str, mentions: list[Mention]) -> list[str]:
        """The ids for a ``sendText`` body's ``mentioned`` on THIS chunk: a mention whose ``@`` token
        falls in this chunk's text. A non-mentionable id (a LID) has no ``@`` token and is never
        included; ``mentionsEveryOne`` is never sent."""
        out: list[str] = []
        for m in mentions:
            digits = _whatsapp_mention_digits(m.user_id)
            if digits and ("@" + digits) in chunk:
                out.append(m.user_id)
        return out

    # ── send ──────────────────────────────────────────────────────────
    async def send(self, recipient: str, message: OutboundMessage) -> SendResult:
        # The net: the host never composes more than MAX_MENTIONS, so more is a bug — refuse before
        # any HTTP rather than let WhatsApp decide. ``mentionsEveryOne`` is never sent (below).
        if len(message.mentions) > MAX_MENTIONS:
            raise ValueError("OutboundMessage.mentions must not exceed MAX_MENTIONS")
        # Before any HTTP, so a refused animation leaves no half-message behind.
        if any(isinstance(m, AnimationRef) and _sticker_fields(m) is None for m in message.media):
            return SendResult(ok=False, error=ANIMATION_UNSUPPORTED)
        ids: list[str] = []
        # A hidden-phone sender arrives as `<digits>@lid` (not `@s.whatsapp.net`) — the bare
        # digits are NOT a phone number and don't route, so keep the full JID for those.
        number = recipient if recipient.endswith("@lid") else recipient.split("@", 1)[0]
        max_chars = self._cfg.max_chars or 600
        # WhatsApp's bold is a SINGLE asterisk; the voicer writes markdown's double one. Convert
        # once, here, before the text is chunked or used as a menu/button body — those two
        # branches never reach the chunker, so a conversion placed in the loop alone would leave
        # them behind.
        text = to_channel_markup(message.text, self.name)
        log_outbound_markup(logger, "whatsapp", message.text, text)
        # A mentionable id whose token the host left out of the text is dropped from ``mentioned``
        # (it would notify nobody); say so once, carrying no id (the log-policy mould).
        for mention in message.mentions:
            digits = _whatsapp_mention_digits(mention.user_id)
            if digits and ("@" + digits) not in text:
                logger.warning("channel=whatsapp event=mention_token_absent")
        async with build_async_client(self._cfg) as client:
            try:
                if message.reaction:
                    # In a GROUP the reaction key needs the author (`participant`) — Baileys matches
                    # the message to react to by the whole key, and a room key without it names no
                    # one. It rides ONLY when the host filled it (a WhatsApp group); a 1:1 reaction
                    # and every other channel leave it empty, so the body is byte-for-byte the one
                    # of before. The schema takes the extra key (no `additionalProperties: false`),
                    # and `reactionMessage` passes the whole key straight to Baileys.
                    key: dict = {"remoteJid": recipient, "fromMe": False,
                                 "id": message.reaction.target_message_id}
                    if message.reaction.author:
                        key["participant"] = message.reaction.author
                    resp = await self._post(client,
                        f"{self._base}/message/sendReaction/{self._instance}",
                        headers=self._headers(),
                        json={"key": key, "reaction": message.reaction.emoji})
                if message.poll is not None:
                    # A poll is EXCLUSIVE of the list/buttons bodies below. The text (if any)
                    # goes FIRST, exactly as a plain reply does, then the poll itself. The
                    # question and the options are third-party text — they are the poll BODY,
                    # never a log value.
                    for chunk in split_message(text, max_chars=max_chars):
                        body: dict = {"number": number, "text": chunk}
                        mentioned = self._mentioned_in(chunk, message.mentions)
                        if mentioned:
                            body["mentioned"] = mentioned
                        resp = await self._post(client,
                            f"{self._base}/message/sendText/{self._instance}",
                            headers=self._headers(), json=body)
                        ids.append(str(resp.json().get("key", {}).get("id", "")))
                    options = list(message.poll.options)
                    resp = await self._post(client,
                        f"{self._base}/message/sendPoll/{self._instance}",
                        headers=self._headers(),
                        json={"number": number, "name": message.poll.question,
                              "selectableCount": len(options) if message.poll.multiple else 1,
                              "values": options})
                    ids.append(str(resp.json().get("key", {}).get("id", "")))
                elif message.list_menu is not None:
                    resp = await self._post(client,
                        f"{self._base}/message/sendList/{self._instance}",
                        headers=self._headers(),
                        json={"number": number, "title": "", "description": text or " ",
                              "buttonText": message.list_menu.button,
                              "sections": [
                                  {"title": s.title,
                                   "rows": [{"rowId": r.id, "title": r.title, "description": ""}
                                            for r in s.rows]}
                                  for s in message.list_menu.sections]})
                    ids.append(str(resp.json().get("key", {}).get("id", "")))
                elif message.buttons:
                    resp = await self._post(client,
                        f"{self._base}/message/sendButtons/{self._instance}",
                        headers=self._headers(),
                        json={"number": number, "title": "", "description": text or " ",
                              "buttons": [{"type": "reply", "displayText": b.title, "id": b.id}
                                          for b in message.buttons]})
                    ids.append(str(resp.json().get("key", {}).get("id", "")))
                else:
                    chunks = split_message(text, max_chars=max_chars)

                    async def _send_chunk(i: int, chunk: str) -> None:
                        body: dict = {"number": number, "text": chunk}
                        mentioned = self._mentioned_in(chunk, message.mentions)
                        if mentioned:
                            body["mentioned"] = mentioned
                        resp = await self._post(client,
                            f"{self._base}/message/sendText/{self._instance}",
                            headers=self._headers(), json=body)
                        ids.append(str(resp.json().get("key", {}).get("id", "")))

                    # Pace the chunks of a long PRIVATE reply when the host turned it on (a short
                    # "typing…" pause between them); a group send and an opted-out message leave
                    # all at once, exactly as before. See ``cogno_gateway.pacing``.
                    await send_paced(chunks, max_chars=max_chars,
                                     pacing=self._pacing_for(recipient, message),
                                     send_chunk=_send_chunk,
                                     show_typing=lambda: self.send_typing(recipient))
                if message.audio is not None:
                    audio_b64 = base64.b64encode(message.audio).decode("ascii")
                    resp = await self._post(client,
                        f"{self._base}/message/sendWhatsAppAudio/{self._instance}",
                        headers=self._headers(), json={"number": number, "audio": audio_b64})
                    ids.append(str(resp.json().get("key", {}).get("id", "")))
                for m in message.media:
                    if isinstance(m, AnimationRef):
                        # An animated sticker: the one body this server version plays without a tap
                        # (its ``sendMedia`` clears the GIF flag of a video). It takes no caption.
                        resp = await self._post(client,
                            f"{self._base}/message/sendSticker/{self._instance}",
                            headers=self._headers(),
                            json={"number": number, **(_sticker_fields(m) or {})})
                        ids.append(str(resp.json().get("key", {}).get("id", "")))
                        continue
                    # A JPEG or PNG goes out as a visible image; anything else as a document.
                    # A document carries its ``fileName`` (see ``_document_name``); an image never
                    # does: the server reads the picture's type from the bytes it downloads, and a
                    # file name would make it re-derive the type from the name instead.
                    is_image = bool(image_mime(m.mime))
                    media_body = {"number": number, "media": m.url or m.ref,
                                  "mediatype": "image" if is_image else "document",
                                  "caption": m.caption}
                    if not is_image:
                        media_body["fileName"] = _document_name(m)
                    resp = await self._post(client,
                        f"{self._base}/message/sendMedia/{self._instance}",
                        headers=self._headers(), json=media_body)
                    ids.append(str(resp.json().get("key", {}).get("id", "")))
            except CALL_ERRORS as exc:
                logger.warning("channel=whatsapp event=send_failed sent=%d error=%s status=%s",
                               len(ids), type(exc).__name__, failure_status(exc))
                return SendResult(ok=False, message_ids=ids, error=failure_detail(exc))
        logger.debug("channel=whatsapp event=message_sent chunks=%d ok=true", len(ids))
        return SendResult(ok=True, message_ids=ids)
