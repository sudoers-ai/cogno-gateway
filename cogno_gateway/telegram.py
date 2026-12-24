"""
cogno_gateway.telegram — the Telegram Bot API channel.

Ported clean-room from the parent ``cogno.gateways.telegram`` and made async
(httpx.AsyncClient), with the FastAPI/DB/feedback coupling removed: this adapter
only verifies, parses, fetches media, and sends. The host owns the webhook route
and injects the per-tenant bot token/secret via ``ChannelConfig``.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import re
from typing import Any, Mapping, Optional
from urllib.parse import quote

import httpx

from cogno_gateway.chunker import split_message
from cogno_gateway.markup import log_outbound_markup, to_channel_markup
from cogno_gateway.net import build_async_client
from cogno_gateway.pacing import resolve as resolve_pacing, send_paced
from cogno_gateway.ports import GatewayError
from cogno_gateway.types import (
    ANIMATION_UNSUPPORTED,
    AnimationRef,
    animation_kind,
    ButtonReply,
    ChannelConfig,
    GroupJoin,
    JoinedMember,
    MEMBERSHIP_JOINED,
    MEMBERSHIP_LEFT,
    MAX_MENTIONS,
    InboundMessage,
    MediaRef,
    Membership,
    Mention,
    MessageKind,
    OutboundMessage,
    PollVote,
    Reaction,
    SendResult,
    image_mime,
    label_mention_token,
)

logger = logging.getLogger("cogno_gateway.telegram")

# THIS bot's own membership of a group (0.1.6), folded from a ``ChatMember`` status. ``creator``
# is not here: a bot cannot own a group. ``restricted`` is decided by its ``is_member`` flag.
_STATUS_JOINED = frozenset({"member", "administrator"})
_STATUS_LEFT = frozenset({"left", "kicked"})

# A PERSON's presence in a group (0.1.28), for a ``chat_member`` join: unlike the bot, a person CAN
# own the group, so ``creator`` counts as present. ``restricted`` is again decided by ``is_member``.
# A JOIN is a transition from absent (``left``/``kicked``/``restricted`` without ``is_member``, or
# an unknown status) INTO one of these.
_STATUS_IN_ROOM = frozenset({"member", "administrator", "creator"})

# The inbound ``Message`` fields that each arrive as ``MessageKind.VIDEO``: a video, a round video
# message, and a GIF (which Telegram delivers as an MPEG-4 animation).
_VIDEO_KEYS = ("video", "video_note", "animation")

_API = "https://api.telegram.org"
_SECRET_HEADER = "x-telegram-bot-api-secret-token"

#: The most answer options a Telegram poll may carry. This channel targets **Bot API 7.0** — the
#: version that added ``setMessageReaction`` and ``reply_parameters``, both of which it uses (and it
#: uses no feature newer than 7.0) — where ``sendPoll``'s ``options`` is a JSON array of **strings**
#: documented as "a list of 2-10 answer options" (core.telegram.org/bots/api#sendpoll). The object
#: form (``InputPollOption``, ``{"text": ...}``) only arrived in Bot API 7.3, so the options go as
#: plain strings and the cap is 10. A poll with MORE options than this is refused with
#: ``poll_unsupported`` and no HTTP call (see :meth:`TelegramChannel._send_poll`) — never truncated,
#: which would silently drop a real choice from the voter's ballot.
_MAX_POLL_OPTIONS = 10
# What ``sendAnimation`` plays (a GIF, or an MP4 without sound), as the file name and type each one
# is uploaded with. An animated WebP is not among them.
_ANIMATION_FILES = {"gif": ("animation.gif", "image/gif"), "mp4": ("animation.mp4", "video/mp4")}

# The typing indicator (``send_typing``) is ephemeral and best-effort: a short timeout so it
# never holds up the turn it runs beside, and no retry (a lost one is refreshed seconds later).
_TYPING_TIMEOUT_SECONDS = 5.0

# One retry, and a short pause before it. Short because the contact is waiting on the other
# side of this call and the host is holding a turn open; a long backoff turns a lost reply
# into a late one, which on a chat channel is barely better.
_RETRY_BACKOFF_SECONDS = 0.5


def _utf16_len(s: str) -> int:
    """The length of ``s`` in UTF-16 code units — Telegram's unit for a message entity's ``offset``
    and ``length`` (core.telegram.org/api/entities). A character outside the Basic Multilingual Plane
    (an emoji, say) is a surrogate PAIR there and counts as TWO, which ``len(s)`` (code points) would
    undercount by one per astral character, pushing every following entity's offset off by that much.
    Encoding to ``utf-16-le`` (no BOM) and halving the byte count gives the unit count directly."""
    return len(s.encode("utf-16-le")) // 2


#: What the bot token becomes wherever this module reports an error. The token sits in the PATH
#: of every Bot API URL (``/bot<TOKEN>/sendMessage``), so masking the value turns that segment
#: into ``/bot[token]/`` and leaves the rest of the text readable.
_TOKEN_MASK = "[token]"


def _redact_token(text: str, token: str) -> str:
    """``text`` with every occurrence of ``token`` replaced by ``[token]``: as written, and
    percent-encoded. A Telegram token has one character a URL escapes, the ``:``, and a proxy that
    echoes the path may write it ``%3A`` or ``%3a``. The match ignores case, so it can only mask
    more, never less. An empty ``token`` masks nothing; the constructor refuses one."""
    if not token:
        return text
    forms = sorted({token, quote(token, safe="")}, key=len, reverse=True)
    return re.sub("|".join(re.escape(f) for f in forms), _TOKEN_MASK, text, flags=re.IGNORECASE)


def _error_detail(exc: "httpx.HTTPError", token: str) -> str:
    """The reason a send failed, for ``SendResult.error``, and never the bot token.

    On a non-2xx, ``raise_for_status`` raises ``HTTPStatusError`` whose ``response`` body carries
    Telegram's ``{"ok": false, "description": "..."}`` (e.g. "chat not found", "can't parse
    entities …"); surface that so a failure is diagnosable. A body that is not JSON is surfaced as
    its text.

    An answer with NO body (a redirect, a proxy's 5xx) has nothing of Telegram's to say, and the
    exception's own text is the one thing that must not stand in for it: httpx writes the request
    URL into it (``Server error '502 Bad Gateway' for url 'https://api.telegram.org/bot<TOKEN>/…'``),
    and the token is in that URL. Measured with a planted token on 0.1.2: a 502 and a 302 with no
    body, and a 500 whose HTML echoed the URL, each put the token into this field and into the
    ``send_failed`` log line. So a bodiless answer reads ``<status> <ExceptionClass>``
    (``502 HTTPStatusError``), which is the whole diagnosis it has.

    Transport errors have no response and no ``description``, and (measured) usually no message
    either: httpx maps httpcore's timeout to ``ReadTimeout(str(inner))`` and that inner exception
    is a bare ``TimeoutError``, so ``str(exc)`` is ``""``. Fall back to the exception CLASS, which
    is the whole diagnosis for this family: ``ReadTimeout`` says the request went out and no answer
    came back, ``ConnectError`` says it never left. Never the empty string. A message that is not
    empty is kept: the address-family walk names the families it tried there (``cogno_gateway.net``).

    Every text that comes from outside (the description, the body, the transport message) goes
    through :func:`_redact_token`. A body can echo the URL, and nothing here proves that a transport
    message never will."""
    resp = getattr(exc, "response", None)
    if resp is not None:
        try:
            desc = resp.json().get("description")
        except Exception:  # noqa: BLE001 — non-JSON body → use raw text
            desc = None
        detail = desc or (resp.text or "").strip()
        if detail:
            return f"{resp.status_code} {_redact_token(str(detail), token)}"
        return f"{resp.status_code} {type(exc).__name__}"
    return _redact_token(str(exc), token) or type(exc).__name__


def _log_status(exc: BaseException) -> str:
    """The HTTP status of a failed call, for a log line: ``none`` when no answer came back."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return "none" if status is None else str(status)


def _is_transport_error(exc: BaseException) -> bool:
    """Did we fail to get an ANSWER, as opposed to getting an answer that said no?

    ``httpx.TransportError`` is the whole family where no HTTP response ever existed — connect
    and read timeouts, dropped connections, pool exhaustion, protocol errors. Everything else a
    send can raise (``HTTPStatusError`` from ``raise_for_status``, at any status) means the server
    answered, and an answer repeated is the same answer.

    This is the ONE predicate the retry turns on. It deliberately does not look at the status
    code: a 4xx is not retried because it is not a transport error, and neither is a 5xx — the
    server took the request and told us what happened to it."""
    return isinstance(exc, httpx.TransportError)


async def _post_once(client: "httpx.AsyncClient", url: str, **kwargs: Any) -> "httpx.Response":
    resp = await client.post(url, **kwargs)
    resp.raise_for_status()
    return resp


def _utf16_slice(units: bytes, offset: Any, length: Any) -> Optional[str]:
    """The text an entity covers, from the UTF-16-LE bytes of the message; ``None`` when the
    offset or length is not a non-negative integer (a ``bool`` is not one) or runs past the end."""
    if isinstance(offset, bool) or isinstance(length, bool):
        return None
    if not isinstance(offset, int) or not isinstance(length, int):
        return None
    if offset < 0 or length <= 0 or 2 * (offset + length) > len(units):
        return None
    return units[2 * offset: 2 * (offset + length)].decode("utf-16-le", errors="replace")


def _reply_id(value: str) -> Optional[int]:
    """``OutboundMessage.reply_to_message_id`` as the positive integer Telegram wants, or ``None``
    (empty, not numeric, zero, negative) — and then the send is the send of before."""
    raw = (value or "").strip()
    if not raw.isdigit():
        return None
    number = int(raw)
    return number if number > 0 else None


class TelegramChannel:
    name = "telegram"

    def __init__(self, config: ChannelConfig) -> None:
        if not config.token:
            raise GatewayError("TelegramChannel requires config.token (bot token)")
        self._cfg = config
        self._token = config.token
        # Group chats (0.1.4): who THIS bot is, read once. The id is the token's prefix before the
        # ``:`` (Telegram tokens are ``<bot id>:<secret>``), so a reply to the bot needs no call;
        # a token without a numeric prefix leaves it ``None`` and the handle answers instead.
        prefix = config.token.split(":", 1)[0]
        self._bot_id: Optional[int] = int(prefix) if prefix.isdigit() else None
        self._bot_handle = (config.bot_username or "").strip().lstrip("@").lower()
        if not config.secret:
            if config.secret_required(default=True):
                logger.warning(
                    "channel=telegram event=verify_fail_closed reason=no_secret_configured — "
                    "inbound is REJECTED by default without a webhook secret; configure one, "
                    "or pass require_secret=False to accept unverified inbound (dev/demo only)")
            else:
                logger.warning("channel=telegram event=verify_open reason=no_secret_configured")


    # ── one HTTP call, with one retry on a transport failure ──────────
    async def _post(self, client: "httpx.AsyncClient", url: str,
                    **kwargs: Any) -> "httpx.Response":
        """POST once; on a TRANSPORT failure, pause briefly and POST exactly once more.

        **We cannot tell "it never arrived" from "it arrived and the answer was lost."** The
        Telegram Bot API has no idempotency key, no client-supplied message id and no cheap
        read-back of what it just accepted, so after a ``ReadTimeout`` the request is genuinely
        in superposition: the request may have been fully received and the reply delivered, and
        only the HTTP response lost on the way home. Nothing here can collapse that, and this
        docstring exists so nobody later reads the retry as if it could.

        Only one sub-family is unambiguous — ``ConnectError``/``ConnectTimeout``/``PoolTimeout``
        happen before any request bytes are written, so nothing could have been delivered. It is
        deliberately NOT used to narrow the retry, because the loss we measured was a read-phase
        timeout: a retry that only covered the provably-safe half would not have saved the
        message it was written for.

        So the choice is made openly, and it is a choice between two harms:

        * a duplicate — the contact sees the same reply twice, understands it in a second, and
          nothing is lost;
        * a silent loss — the contact's message showed as delivered on their side, so they have
          no reason to repeat it, and our reply is simply gone. Nobody notices and nothing
          recovers it.

        On a conversational text channel the duplicate is strictly the lesser harm, so we retry.
        The scope where that stops being true is a channel with per-message billing or a
        provider template (WhatsApp Cloud) — which is one reason this lands here and not there.

        The retry is per **HTTP call**, not per ``send()``, and that bound is the point: with a
        1558-char reply split into chunks, retrying the whole send would re-deliver every chunk
        that already succeeded, for certain. Retrying the one call that failed confines the
        maybe-duplicate to a single chunk."""
        try:
            return await _post_once(client, url, **kwargs)
        except httpx.HTTPError as exc:
            if not _is_transport_error(exc):
                raise
            # WARNING, not DEBUG: a retry is a handled/recovered condition (LOGGING.md), and it
            # is the only record that this reply may now exist twice on the contact's phone.
            # The CLASS only, never ``str(exc)``: a log line carries no text the exception wrote.
            logger.warning("channel=telegram event=send_retry attempt=2 after=%s",
                           type(exc).__name__)
        await asyncio.sleep(_RETRY_BACKOFF_SECONDS)
        return await _post_once(client, url, **kwargs)

    # ── verify ────────────────────────────────────────────────────────
    def verify(self, *, headers: Mapping[str, str], body: bytes) -> bool:
        if not self._cfg.secret:
            if self._cfg.secret_required(default=True):   # production: no secret → reject forged updates
                logger.warning("channel=telegram event=verify_denied reason=secret_required — "
                               "configure a webhook secret, or pass require_secret=False to "
                               "accept unverified inbound (dev/demo only)")
                return False
            return True  # dev/demo: secret token not configured → host guards the route
        got = headers.get(_SECRET_HEADER) or headers.get("X-Telegram-Bot-Api-Secret-Token") or ""
        ok = hmac.compare_digest(got.encode(), self._cfg.secret.encode())
        if not ok:
            logger.warning("channel=telegram event=verify_failed reason=invalid_secret_token")
        return ok

    # ── parse inbound ─────────────────────────────────────────────────
    def parse_inbound(self, payload: dict) -> Optional[InboundMessage]:
        member = payload.get("my_chat_member")
        if member:
            return self._parse_my_chat_member(member)
        chat_member = payload.get("chat_member")
        if chat_member:
            return self._parse_chat_member(chat_member)
        reaction = payload.get("message_reaction")
        if reaction:
            return self._parse_reaction(reaction)
        callback = payload.get("callback_query")
        if callback:
            return self._parse_callback(callback)
        poll_answer = payload.get("poll_answer")
        if poll_answer:
            return self._parse_poll_answer(poll_answer)
        message = payload.get("message")
        if not message:
            return None  # edits/etc. — ignored
        return self._parse_message(message)

    @staticmethod
    def _is_group(chat: dict) -> bool:
        """Is this chat a group? Group traffic drops at parse unless the host opted in
        (``ChannelConfig.accept_groups``). Without the drop the only guard was BotFather's
        privacy mode, an external toggle: a @mention delivered from a group ran a turn keyed by
        the GROUP chat id — one shared auto-GUEST session/memory for every member. A button tap
        and a reaction in a group drop whatever the switch says (Phase 1 sends no buttons)."""
        return chat.get("type") in ("group", "supergroup")

    def _parse_callback(self, callback: dict) -> Optional[InboundMessage]:
        chat = (callback.get("message", {}) or {}).get("chat", {})
        if self._is_group(chat):
            return None  # 1:1 only
        data = callback.get("data", "")
        # Telegram echoes only callback_data; the title is not resent.
        return InboundMessage(
            channel=self.name, sender=str(chat.get("id", "")), kind=MessageKind.INTERACTIVE,
            message_id=str((callback.get("message", {}) or {}).get("message_id", "")),
            text=data, selection=ButtonReply(id=data, title=data), raw=callback)

    def _parse_reaction(self, reaction: dict) -> Optional[InboundMessage]:
        chat = reaction.get("chat", {})
        if self._is_group(chat):
            return None  # reactions are 1:1 feedback only
        new = reaction.get("new_reaction", [])
        if not new or new[0].get("type") != "emoji":
            return None
        return InboundMessage(
            channel=self.name, sender=str(chat.get("id", "")), kind=MessageKind.REACTION,
            reaction=Reaction(emoji=new[0].get("emoji", ""),
                              target_message_id=str(reaction.get("message_id", ""))),
            raw=reaction,
        )

    def _parse_poll_answer(self, answer: dict) -> Optional[InboundMessage]:
        """A ``poll_answer``: a vote on a poll THIS bot sent, which Telegram delivers only for a
        NON-ANONYMOUS poll (the kind this channel sends). It names the poll by ``poll_id`` — never
        by a message id, which Telegram does not carry here — the voter by ``user.id``, and the
        choice as ``option_ids``, the ZERO-BASED indices into the poll's options, in the order the
        voter selected them.

        The choice reads into :attr:`PollVote.option_ids` (indices, Telegram's own shape), NOT
        :attr:`PollVote.selected` (which is WhatsApp option NAMES — the two never share a field, so
        an option literally named "1" can never be confused with the index 1). Three cases, and only
        these:

        * a PRESENT, EMPTY ``option_ids`` → a RETRACTION (``retracted=True``, ``option_ids=None``):
          an explicit withdrawal, a real state Telegram reports distinctly;
        * a PRESENT, non-empty list in which EVERY entry is an index (an ``int``, and ``bool`` is
          not one here) → ``option_ids`` is that tuple, ORDER PRESERVED, so a host tells one vote
          from a later re-vote by the ordered list;
        * ABSENT, a non-list, or ANY entry that is not an index → the WHOLE vote is UNREAD
          (``option_ids=None``, ``retracted=False``): never a retraction, and never a partial read
          (one illegible entry voids the vote, as the host treats an unmatched name).

        ``selected`` stays ``None`` throughout (Telegram carries no names). ``poll_id`` rides in
        :attr:`PollVote.poll_id`, the field reserved for exactly this — WhatsApp names a vote by the
        creating message, Telegram by this id — and ``poll_message_id`` stays ``""`` because Telegram
        gives none; inventing one would tie the vote to a message that does not exist.

        A ``poll_answer`` without a voter ``user.id`` is dropped (``None``): a non-anonymous vote
        always names its voter, and one without is malformed. No option index or poll id is a log
        value here, and no new ``event=`` is emitted — the branch mirrors the others, which log
        nothing at parse."""
        user = answer.get("user") or {}
        user_id = str(user.get("id", "") or "")
        if not user_id:
            return None  # a non-anonymous vote always names its voter; without one, drop
        raw_ids = answer.get("option_ids")
        option_ids: Optional[tuple[int, ...]] = None
        retracted = False
        if isinstance(raw_ids, list):
            if not raw_ids:
                retracted = True  # a present, EMPTY list is an explicit withdrawal
            elif all(isinstance(i, int) and not isinstance(i, bool) for i in raw_ids):
                option_ids = tuple(raw_ids)  # every entry an index → read, order preserved
            # else: a mixed/illegible list → the WHOLE vote is unread (both stay default)
        # an absent / non-list option_ids → unread (both stay default), never a retraction
        return InboundMessage(
            channel=self.name, sender=user_id, kind=MessageKind.POLL_VOTE,
            poll_vote=PollVote(poll_id=str(answer.get("poll_id", "") or ""),
                               option_ids=option_ids, retracted=retracted),
            raw=answer,
        )

    def _parse_message(self, message: dict) -> Optional[InboundMessage]:
        chat = message.get("chat", {})
        group: dict = {}
        if self._is_group(chat):
            if not self._cfg.accept_groups:
                return None  # 1:1 only unless the host opted in — see _is_group
            status = self._service_membership(message)
            if status is not None:
                return self._membership(chat, status)
            join = self._service_group_join(message, chat)
            if join is not None:
                return join
            fields = self._group_fields(message, chat)
            if fields is None:
                return None
            group = fields
        sender = str(chat.get("id", ""))
        message_id = str(message.get("message_id", ""))
        reply_to = (message.get("reply_to_message", {}) or {}).get("text", "") or ""

        def mk(kind: MessageKind, *, text: str = "",
               media: Optional[MediaRef] = None) -> InboundMessage:
            return InboundMessage(channel=self.name, sender=sender, kind=kind,
                                  message_id=message_id, text=text, media=media,
                                  reply_to=reply_to, raw=message, **group)

        if message.get("text"):
            return mk(MessageKind.TEXT, text=message["text"])
        if "voice" in message or "audio" in message:
            a = message.get("voice") or message.get("audio") or {}
            return mk(MessageKind.AUDIO, text=message.get("caption", ""),
                      media=MediaRef(ref=a.get("file_id", ""),
                                     mime=a.get("mime_type", "audio/ogg")))
        if "photo" in message:
            photo = message["photo"][-1] if message["photo"] else {}  # largest size
            return mk(MessageKind.IMAGE, text=message.get("caption", ""),
                      media=MediaRef(ref=photo.get("file_id", ""), mime="image/jpeg"))
        # A video, a round video message (``video_note``) and a GIF (``animation``) are all
        # VIDEO. Checked BEFORE ``document``: Telegram also sets ``document`` on an animation,
        # for backward compatibility, and that one must not arrive as a file. A ``video_note``
        # carries no ``mime_type`` (it is always MPEG-4) and never a caption.
        for key in _VIDEO_KEYS:
            if key in message:
                v = message[key] or {}
                return mk(MessageKind.VIDEO, text=message.get("caption", ""),
                          media=MediaRef(ref=v.get("file_id", ""),
                                         mime=v.get("mime_type") or "video/mp4",
                                         filename=v.get("file_name", "")))
        if "document" in message:
            d = message["document"]
            return mk(MessageKind.DOCUMENT, text=message.get("caption", ""),
                      media=MediaRef(ref=d.get("file_id", ""), mime=d.get("mime_type", ""),
                                     filename=d.get("file_name", "")))
        return mk(MessageKind.UNKNOWN)

    # ── group chats (0.1.6): THIS bot joined or left a room ─────────────────────────────
    def _parse_my_chat_member(self, update: Any) -> Optional[InboundMessage]:
        """``my_chat_member``: Telegram's own record that THIS bot's status in a chat changed.
        It is the only event that reports a REMOVAL — a bot that was kicked receives no service
        message in a room it is no longer in. Drops with the switch off, outside a group, in a
        forum (whose topics Phase 1 cannot address), and when the member is not this bot."""
        if not isinstance(update, dict):
            return None
        chat = update.get("chat") or {}
        new = update.get("new_chat_member") or {}
        if (not self._cfg.accept_groups or not isinstance(chat, dict) or not self._is_group(chat)
                or chat.get("is_forum") is True or not isinstance(new, dict)
                or not self._is_this_bot(new.get("user"))):
            return None
        status = new.get("status")
        if status in _STATUS_JOINED or (status == "restricted" and new.get("is_member") is True):
            return self._membership(chat, MEMBERSHIP_JOINED)
        if status in _STATUS_LEFT or (status == "restricted" and new.get("is_member") is False):
            return self._membership(chat, MEMBERSHIP_LEFT)
        return None

    def _service_membership(self, message: dict) -> Optional[str]:
        """The service messages that say THIS bot joined or left, or ``None``. Every bot
        receives service messages whatever its privacy mode (core.telegram.org/bots/features,
        read 2026-11-02), so a join is seen even before a webhook subscribes to
        ``my_chat_member``. ``group_chat_created``: the bot was among the group's first members.
        A group upgraded to a supergroup gets a NEW chat id: ``migrate_from_chat_id`` arrives
        in the new room (joined) and ``migrate_to_chat_id`` in the old one (left)."""
        added = message.get("new_chat_members")
        if isinstance(added, list) and any(self._is_this_bot(u) for u in added):
            return MEMBERSHIP_JOINED
        if self._is_this_bot(message.get("left_chat_member")):
            return MEMBERSHIP_LEFT
        if message.get("group_chat_created") is True or message.get("migrate_from_chat_id"):
            return MEMBERSHIP_JOINED
        if message.get("migrate_to_chat_id"):
            return MEMBERSHIP_LEFT
        return None

    def _membership(self, chat: dict, status: str) -> Optional[InboundMessage]:
        if chat.get("is_forum") is True:
            return None
        room = chat.get("id")
        if isinstance(room, bool) or not isinstance(room, (int, str)) or str(room) == "":
            return None
        title = chat.get("title")
        return InboundMessage(
            channel=self.name, sender=str(room), kind=MessageKind.MEMBERSHIP,
            conversation_id=str(room),
            membership=Membership(status=status, title=title if isinstance(title, str) else ""))

    # ── group chats (0.1.28): a PERSON (never this bot) joined a room ──────────────────
    def _parse_chat_member(self, update: Any) -> Optional[InboundMessage]:
        """``chat_member``: Telegram's record that ANOTHER member's status in a chat changed. It
        is the only shape that reports a join by INVITE LINK (no service message is posted for
        one), which is why the webhook subscribes to it — and Telegram sends it only to a bot that
        is an administrator of the room.

        A ``MessageKind.GROUP_JOIN`` with one member comes out ONLY for a real transition INTO the
        room: the old status was absent (``left``/``kicked``/``restricted`` without ``is_member``,
        or unknown) and the new status is present (``member``/``administrator``/``creator``, or
        ``restricted`` WITH ``is_member``). Everything else drops: the bot's own change (that is
        ``my_chat_member``), another bot, a promotion or demotion, a leave, and a re-delivery whose
        old and new status are both present — so a repeated update never becomes a second join."""
        if not isinstance(update, dict):
            return None
        chat = update.get("chat") or {}
        if (not self._cfg.accept_groups or not isinstance(chat, dict) or not self._is_group(chat)
                or chat.get("is_forum") is True):
            return None
        new = update.get("new_chat_member")
        old = update.get("old_chat_member")
        if not isinstance(new, dict) or not isinstance(old, dict):
            return None
        user = new.get("user")
        if not isinstance(user, dict) or self._is_this_bot(user) or user.get("is_bot") is True:
            return None  # the bot (my_chat_member's business) and other bots are never welcomed
        if self._in_room(old) or not self._in_room(new):
            return None  # only absent → present is a join
        member = self._joined_member(user)
        if member is None:
            return None
        return self._group_join(chat, (member,))

    def _service_group_join(self, message: dict, chat: dict) -> Optional[InboundMessage]:
        """``new_chat_members`` naming PEOPLE other than this bot → a ``GROUP_JOIN``. The bot's own
        arrival is handled first by :meth:`_service_membership`, so by here the batch adds only
        others; other bots are skipped. ``None`` when nobody is left (the message then parses as
        before, kind ``UNKNOWN``)."""
        added = message.get("new_chat_members")
        if not isinstance(added, list):
            return None
        members = []
        for user in added:
            if not isinstance(user, dict) or self._is_this_bot(user) or user.get("is_bot") is True:
                continue
            member = self._joined_member(user)
            if member is not None:
                members.append(member)
        if not members:
            return None
        return self._group_join(chat, tuple(members),
                                message_id=str(message.get("message_id", "") or ""))

    @staticmethod
    def _in_room(member: dict) -> bool:
        """Is this ``ChatMember`` currently IN the room? ``restricted`` counts only with
        ``is_member`` true; ``left``/``kicked``/unknown are out."""
        status = member.get("status")
        if status in _STATUS_IN_ROOM:
            return True
        return status == "restricted" and member.get("is_member") is True

    @staticmethod
    def _joined_member(user: dict) -> Optional[JoinedMember]:
        """A Telegram ``User`` → a :class:`JoinedMember`, or ``None`` when it has no usable id.
        ``name`` is the display name (``first_name`` plus ``last_name``, else the ``@username``,
        else ``""``) — third-party text, carried only for a host that greets by name."""
        uid = user.get("id")
        if isinstance(uid, bool) or not isinstance(uid, (int, str)) or str(uid) == "":
            return None
        first = user.get("first_name") if isinstance(user.get("first_name"), str) else ""
        last = user.get("last_name") if isinstance(user.get("last_name"), str) else ""
        name = " ".join(p for p in (first, last) if p).strip()
        if not name and isinstance(user.get("username"), str):
            name = user["username"]
        return JoinedMember(user_id=str(uid), name=name)

    def _group_join(self, chat: dict, members: "tuple[JoinedMember, ...]", *,
                    message_id: str = "") -> Optional[InboundMessage]:
        """Assemble the ``GROUP_JOIN``: ``sender`` and ``conversation_id`` are the room, ``author``
        stays empty (who added them is not carried), and no ``raw`` is attached — the event carries
        only the joined members. Drops a forum (Phase 1 does not address its topics) and a chat with
        no usable id."""
        if chat.get("is_forum") is True or not members:
            return None
        room = chat.get("id")
        if isinstance(room, bool) or not isinstance(room, (int, str)) or str(room) == "":
            return None
        return InboundMessage(
            channel=self.name, sender=str(room), kind=MessageKind.GROUP_JOIN,
            message_id=message_id, conversation_id=str(room),
            group_join=GroupJoin(members=members))

    # ── group chats (0.1.4): the room, the author, and whether the bot was called ──────
    def _group_fields(self, message: dict, chat: dict) -> Optional[dict]:
        """The group fields of a group ``message``, or ``None`` when it must drop.

        ``sender`` stays the ROOM's ``chat.id`` (set by the caller) and ``conversation_id`` is
        the same value; ``author`` is the member. Drops: a message posted on behalf of a chat
        (``sender_chat`` — an anonymous admin, a post forwarded from a linked channel), which no
        person's identity can answer for; one with no ``from``; and a forum supergroup
        (``is_forum``), whose topics a reply would have to address and Phase 1 does not."""
        sender = message.get("from")
        if (message.get("sender_chat") is not None or not isinstance(sender, dict)
                or chat.get("is_forum") is True):
            return None
        author = sender.get("id")
        if isinstance(author, bool) or not isinstance(author, (int, str)) or str(author) == "":
            return None
        if "text" in message:
            text, entities = message.get("text"), message.get("entities")
        else:
            text, entities = message.get("caption"), message.get("caption_entities")
        return {
            "conversation_id": str(chat.get("id", "")),
            "author": str(author),
            "author_is_bot": sender.get("is_bot") is True,
            "mentions_bot": self._mentions_bot(text, entities),
            "reply_to_bot": self._is_this_bot(
                (message.get("reply_to_message") or {}).get("from")),
        }

    def _is_this_bot(self, user: Any) -> bool:
        """Is ``user`` (a Bot API ``User``) this bot? By id when the token carries one; by the
        handle otherwise — and then only a user Telegram marks ``is_bot``, so a PERSON whose
        username happens to equal the handle is never read as the bot."""
        if not isinstance(user, dict):
            return False
        uid = user.get("id")
        if self._bot_id is not None:
            return not isinstance(uid, bool) and uid == self._bot_id
        username = user.get("username")
        return (bool(self._bot_handle) and user.get("is_bot") is True
                and isinstance(username, str) and username.lower() == self._bot_handle)

    def _mentions_bot(self, text: Any, entities: Any) -> bool:
        """Does an entity of ``text`` call THIS bot? Three kinds count: a ``mention`` whose text
        is ``@<handle>``, a ``text_mention`` of this bot's user, and a ``bot_command`` addressed
        ``/<cmd>@<handle>``. The text alone is never read: the handle inside a URL carries no
        entity, and is no mention.

        Entity offsets and lengths are in **UTF-16 code units** (the Bot API's unit), not in
        Python code points: an emoji outside the BMP before the mention shifts every later
        offset by one per emoji. Anything malformed (not a list, not a dict, a non-integer or
        out-of-range offset) is skipped — never raised."""
        if not isinstance(text, str) or not isinstance(entities, list):
            return False
        units = text.encode("utf-16-le")
        for ent in entities:
            if not isinstance(ent, dict):
                continue
            kind = ent.get("type")
            if kind == "text_mention":
                if self._is_this_bot(ent.get("user")):
                    return True
                continue
            if kind not in ("mention", "bot_command") or not self._bot_handle:
                continue
            piece = _utf16_slice(units, ent.get("offset"), ent.get("length"))
            if piece is None:
                continue
            piece = piece.lower()
            if kind == "mention" and piece == "@" + self._bot_handle:
                return True
            if kind == "bot_command" and "@" in piece \
                    and piece.rsplit("@", 1)[1] == self._bot_handle:
                return True
        return False

    # ── fetch media (getFile → download) ──────────────────────────────
    async def reads_all_group_messages(self, *, timeout: float = 3.0) -> Optional[bool]:
        """``getMe``'s ``can_read_all_group_messages`` for THIS bot (0.1.6): ``False`` = privacy
        mode ON (Telegram delivers only commands to the bot, replies to it and service
        messages), ``True`` = off, ``None`` = unknown (any failure). One ``GET``, no retry, a
        short timeout: a host asks it beside a room's registration, not on a turn."""
        from cogno_gateway.telegram_provisioning import reads_all_of
        try:
            async with build_async_client(timeout=timeout) as client:
                resp = await client.get(f"{_API}/bot{self._token}/getMe")
            return reads_all_of(resp.json() if resp.status_code < 500 else {})
        except Exception as exc:  # noqa: BLE001 — unknown, never a failure of the caller
            logger.warning("channel=telegram event=getme_failed error=%s", type(exc).__name__)
            return None

    async def fetch_media(self, ref: MediaRef) -> bytes:
        async with build_async_client(self._cfg) as client:
            r = await client.get(f"{_API}/bot{self._token}/getFile",
                                  params={"file_id": ref.ref})
            r.raise_for_status()
            file_path = r.json().get("result", {}).get("file_path", "")
            if not file_path:
                raise GatewayError(f"Telegram getFile returned no file_path for {ref.ref!r}")
            dl = await client.get(f"{_API}/file/bot{self._token}/{file_path}")
            dl.raise_for_status()
            return dl.content

    async def send_typing(self, recipient: str, *, recording: bool = False) -> bool:
        """The "typing…" chat action (``sendChatAction``). One POST, NO retry, a short timeout:
        it is ephemeral and best-effort, the opposite of :meth:`send`'s duplicate-averse retry —
        a lost indicator is nothing, and a turn's keepalive calls this again in a few seconds
        anyway. Telegram expires the action ~5s after this call, so a caller refreshes it.

        ``recording`` sends ``record_voice`` (a voice note on its way) instead of ``typing``.
        Any transport failure is swallowed and reported as ``False`` (logged WARNING, the class
        only): a typing indicator must never raise into the turn running behind it."""
        action = "record_voice" if recording else "typing"
        try:
            async with build_async_client(self._cfg, timeout=_TYPING_TIMEOUT_SECONDS) as client:
                resp = await _post_once(
                    client, f"{_API}/bot{self._token}/sendChatAction",
                    json={"chat_id": recipient, "action": action})
            return resp.status_code < 400
        except httpx.HTTPError as exc:
            logger.warning("channel=telegram event=typing_failed error=%s", type(exc).__name__)
            return False

    def _pacing_for(self, recipient: str, message: OutboundMessage):
        """The chunk pacing for THIS send, or ``None`` to send every chunk at once. A Telegram 1:1
        chat id is a POSITIVE integer (the user's id); a group/supergroup id is negative and a
        public chat is an ``@username`` — so "private" is a bare-digits recipient, and anything
        else is read as a group and never paced (``cogno_gateway.pacing.resolve``)."""
        return resolve_pacing(self._cfg.chunk_pacing,
                              is_private=recipient.isdigit(), pace=message.pace)

    # ── send ──────────────────────────────────────────────────────────
    def mention_token(self, user_id: str, label: str = "") -> str:
        """How a Telegram @-mention appears in the text: the plain ``label``, no ``@`` (the shared
        token-is-the-label rule, ``label_mention_token``). Telegram notifies the member NOT through
        the token but through a ``text_mention`` entity placed OVER this label at send (see
        :meth:`send`), so the token stays the name the room reads and nothing is hard-coded here."""
        return label_mention_token(user_id, label)

    def _mention_entities(self, chunk: str, mentions: list[Mention]) -> list[dict]:
        """The Telegram ``text_mention`` entities for THIS chunk: one per mention whose token occurs
        in it, spanning the token and carrying the member's numeric ``user.id`` — which is how
        Telegram pings a member who has no public ``@username``.

        The token is :meth:`mention_token` (the member's ``label``), the same value the host put in
        the text, so the entity lands exactly on the name the room sees; ``chunk.find`` takes its
        first occurrence. ``offset`` and ``length`` are in UTF-16 code units (:func:`_utf16_len`),
        Telegram's unit — so an emoji before or inside the token, being a surrogate pair, counts as
        two and the following entities still line up. A mention whose token is empty, is absent from
        this chunk, or whose ``user_id`` is not a Telegram numeric id yields no entity (the absent
        case is logged once in :meth:`send`, carrying no id)."""
        out: list[dict] = []
        for m in mentions:
            token = self.mention_token(m.user_id, m.label)
            if not token:
                continue
            idx = chunk.find(token)
            if idx < 0:
                continue
            try:
                uid = int(m.user_id)
            except (TypeError, ValueError):
                continue
            out.append({"type": "text_mention",
                        "offset": _utf16_len(chunk[:idx]),
                        "length": _utf16_len(token),
                        "user": {"id": uid}})
        return out

    async def send(self, recipient: str, message: OutboundMessage) -> SendResult:
        """Send a reply. Each provider call goes through :meth:`_post`, which retries once on a
        transport failure — read that method before changing anything here, the duplicate-message
        trade-off is written there.

        ``message_ids`` stays best-effort: when a call times out and its retry succeeds, the id
        recorded is the retry's. If the first attempt did land after all, that copy's id was
        never returned to us and cannot be listed. A missing id is not evidence a message was
        not delivered — nothing in this class can produce that evidence.

        A reply carrying a :class:`Poll` is sent by :meth:`_send_poll`: any text goes FIRST,
        through the same path as a plain reply, then the poll — as on WhatsApp — so an
        introduction is never silently dropped. Buttons and media do not ride with a poll.

        A group reply's ``mentions`` become ``text_mention`` entities on the chunk that carries each
        member's token (see :meth:`_mention_entities`); the token itself is the plain name, so a
        reply with no mention is byte for byte what it was. The net: more than ``MAX_MENTIONS`` on one
        message raises ``ValueError`` before any HTTP (mirrors ``EvolutionChannel.send``), and it sits
        above the poll branch so it guards that path too."""
        if len(message.mentions) > MAX_MENTIONS:
            raise ValueError("OutboundMessage.mentions must not exceed MAX_MENTIONS")
        # Before any HTTP, so a refused animation leaves no half-message behind.
        if any(isinstance(m, AnimationRef) and animation_kind(m) not in _ANIMATION_FILES
               for m in message.media):
            return SendResult(ok=False, error=ANIMATION_UNSUPPORTED)
        if message.poll is not None:
            return await self._send_poll(recipient, message)
        ids: list[str] = []
        max_chars = self._cfg.max_chars or 600
        # Bold into this channel's dialect BEFORE chunking, so the pair is still intact when it
        # is read (a run split across two chunks has no closing half left to match). Every guard
        # that reads the reply — the PII backstop, the preserved-term check, synthesis drift,
        # grounding — ran upstream of this library, so nothing downstream of here saw the text
        # this changes.
        text = to_channel_markup(message.text, self.name)
        log_outbound_markup(logger, "telegram", message.text, text)
        # A mention whose token the host left out of the FINAL text notifies nobody (it has no span
        # to place an entity over); say so once, carrying no id (the log-policy mould). Mirrors
        # ``EvolutionChannel.send``. The entities themselves are built per chunk below.
        for mention in message.mentions:
            token = self.mention_token(mention.user_id, mention.label)
            if token and token not in text:
                logger.warning("channel=telegram event=mention_token_absent")
        async with build_async_client(self._cfg) as client:
            try:
                if message.reaction:
                    await self._post(
                        client, f"{_API}/bot{self._token}/setMessageReaction",
                        json={"chat_id": recipient,
                              "message_id": int(message.reaction.target_message_id or 0),
                              "reaction": [{"type": "emoji", "emoji": message.reaction.emoji}]})
                chunks = split_message(text, max_chars=max_chars)
                markup = None
                # Telegram has no native list UI — render buttons and list rows alike
                # as an inline keyboard (one option per row).
                kb_buttons = list(message.buttons)
                if message.list_menu is not None:
                    kb_buttons += [r for s in message.list_menu.sections for r in s.rows]
                if kb_buttons:
                    markup = {"inline_keyboard": [
                        [{"text": b.title, "callback_data": b.id}] for b in kb_buttons]}
                    if not chunks:
                        chunks = [text or " "]   # buttons need a message body
                reply_to = _reply_id(message.reply_to_message_id)

                async def _send_chunk(i: int, chunk: str) -> None:
                    body: dict = {"chat_id": recipient, "text": chunk}
                    if reply_to is not None and i == 0:
                        # The FIRST chunk only: it is the one that says whom the bot answers.
                        # ``allow_sending_without_reply`` so a deleted original never costs the
                        # reply itself.
                        body["reply_parameters"] = {"message_id": reply_to,
                                                    "allow_sending_without_reply": True}
                    entities = self._mention_entities(chunk, message.mentions)
                    if entities:
                        # This gateway sets NO ``parse_mode`` on ``sendMessage`` (see
                        # ``cogno_gateway.markup`` — the body is sent literally), so these
                        # offset-based entities are the only parse surface and the two cannot
                        # collide: Telegram would ignore ``parse_mode`` whenever ``entities`` is
                        # present anyway. The text is unchanged; each ``text_mention`` lands on its
                        # own token.
                        body["entities"] = entities
                    if markup and i == len(chunks) - 1:
                        body["reply_markup"] = markup
                    resp = await self._post(client, f"{_API}/bot{self._token}/sendMessage",
                                            json=body)
                    ids.append(str(resp.json().get("result", {}).get("message_id", "")))

                # Pace the chunks of a long PRIVATE reply when the host turned it on (a short
                # "typing…" pause between them); a group send and an opted-out message leave all
                # at once, exactly as before. ``send_paced`` is a plain loop when pacing is
                # ``None``. See ``cogno_gateway.pacing``.
                await send_paced(chunks, max_chars=max_chars,
                                 pacing=self._pacing_for(recipient, message),
                                 send_chunk=_send_chunk,
                                 show_typing=lambda: self.send_typing(recipient))
                if message.audio is not None:
                    resp = await self._post(
                        client, f"{_API}/bot{self._token}/sendVoice",
                        data={"chat_id": recipient},
                        files={"voice": (f"voice.{message.audio_format}", message.audio,
                                         "audio/ogg")})
                    ids.append(str(resp.json().get("result", {}).get("message_id", "")))
                for m in message.media:
                    if isinstance(m, AnimationRef) and m.data:
                        form = {"chat_id": recipient}
                        if m.caption:
                            form["caption"] = m.caption
                        name, mime = _ANIMATION_FILES[animation_kind(m)]
                        resp = await self._post(
                            client, f"{_API}/bot{self._token}/sendAnimation", data=form,
                            files={"animation": (name, m.data, mime)})
                    elif isinstance(m, AnimationRef):
                        body = {"chat_id": recipient, "animation": m.url}
                        if m.caption:
                            body["caption"] = m.caption
                        resp = await self._post(
                            client, f"{_API}/bot{self._token}/sendAnimation", json=body)
                    elif image_mime(m.mime):
                        body = {"chat_id": recipient, "photo": m.url or m.ref}
                        if m.caption:
                            body["caption"] = m.caption
                        resp = await self._post(
                            client, f"{_API}/bot{self._token}/sendPhoto", json=body)
                    else:
                        body = {"chat_id": recipient, "document": m.url or m.ref}
                        if m.caption:
                            body["caption"] = m.caption
                        resp = await self._post(
                            client, f"{_API}/bot{self._token}/sendDocument", json=body)
                    ids.append(str(resp.json().get("result", {}).get("message_id", "")))
            except httpx.HTTPError as exc:
                # The log line names what happened by CLASS and STATUS only, never by text the
                # exception or the provider wrote: ``str(exc)`` carried the bot token (see
                # ``_error_detail``). Telegram's own wording goes to the host in
                # ``SendResult.error``, with the token masked.
                logger.warning("channel=telegram event=send_failed sent=%d error=%s status=%s",
                               len(ids), type(exc).__name__, _log_status(exc))
                return SendResult(ok=False, message_ids=ids,
                                  error=_error_detail(exc, self._token))
        logger.debug("channel=telegram event=message_sent chunks=%d ok=true", len(ids))
        return SendResult(ok=True, message_ids=ids)

    async def _send_poll(self, recipient: str, message: OutboundMessage) -> SendResult:
        """Send a native Telegram poll (0.1.15): any text FIRST, then the poll, and name it back.

        **Text first, then the poll, as on WhatsApp.** The host builds ONE ``OutboundMessage``
        (an introduction plus the poll) for every channel, so the Telegram path must send the text
        before the poll exactly as ``EvolutionChannel`` does — an early return that dropped the text
        would lose the introduction on Telegram alone, silently. The text goes through the SAME path
        a plain reply takes (the bold dialect, then the chunker); buttons and media do NOT ride with
        a poll. If the text send FAILS, the poll is NOT sent and the error returns, as the whole
        send fails when a text chunk fails. ``message_ids`` carries the text ids then the poll's, in
        order; without text it is just the poll's.

        **Non-anonymous on purpose.** Telegram's ``poll_answer`` update identifies a poll by a
        poll id and carries the voter only when the poll is NOT anonymous; an anonymous poll
        reports no voter at all. So ``is_anonymous`` is always ``False`` here — this channel exists
        to route a vote back to a turn, which an anonymous poll could not. The created poll's id is
        returned in :attr:`SendResult.poll_id` (``result.poll.id``), the key a host stores to tie a
        later vote to this poll.

        ``allows_multiple_answers`` mirrors ``Poll.multiple``. The options go as a JSON array of
        strings (the Bot API 7.0 shape this channel targets — see :data:`_MAX_POLL_OPTIONS`).

        A poll with MORE than :data:`_MAX_POLL_OPTIONS` options is REFUSED with ``poll_unsupported``
        BEFORE any send — not even the introductory text goes out, so a refused poll leaves no
        orphaned half-message behind — and never truncated, which would silently drop a choice from
        the ballot. The ``Poll`` type already rejects fewer than two options and a case-only
        duplicate at construction, so the only bound left to the channel is its provider's upper cap.

        The question and the options are third-party text (the poll body), so no log line carries
        them; a failure is named by class and status exactly as :meth:`send`'s is, through the same
        token-masking :func:`_error_detail`. Each provider call goes through :meth:`_post`, which
        retries once on a transport failure."""
        poll = message.poll
        assert poll is not None  # only reached from send() under `message.poll is not None`
        if len(poll.options) > _MAX_POLL_OPTIONS:
            return SendResult(ok=False, error="poll_unsupported")
        ids: list[str] = []
        max_chars = self._cfg.max_chars or 600
        text = to_channel_markup(message.text, self.name)
        log_outbound_markup(logger, "telegram", message.text, text)
        async with build_async_client(self._cfg) as client:
            try:
                for chunk in split_message(text, max_chars=max_chars):
                    resp = await self._post(client, f"{_API}/bot{self._token}/sendMessage",
                                            json={"chat_id": recipient, "text": chunk})
                    ids.append(str(resp.json().get("result", {}).get("message_id", "")))
                resp = await self._post(client, f"{_API}/bot{self._token}/sendPoll", json={
                    "chat_id": recipient,
                    "question": poll.question,
                    "options": list(poll.options),
                    "is_anonymous": False,
                    "allows_multiple_answers": poll.multiple,
                })
            except httpx.HTTPError as exc:
                logger.warning("channel=telegram event=send_failed sent=%d error=%s status=%s",
                               len(ids), type(exc).__name__, _log_status(exc))
                return SendResult(ok=False, message_ids=ids, error=_error_detail(exc, self._token))
        result = resp.json().get("result", {}) or {}
        ids.append(str(result.get("message_id", "")))
        poll_id = str((result.get("poll") or {}).get("id", ""))
        logger.debug("channel=telegram event=message_sent chunks=%d ok=true", len(ids))
        return SendResult(ok=True, message_ids=ids, poll_id=poll_id)
