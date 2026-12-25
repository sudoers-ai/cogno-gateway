"""
cogno_gateway.web — the Web/HTTP channel.

The simplest adapter: no external provider, no httpx. It (de)serializes the
host's own front-end JSON contract — the one cogno-cloud-ui's chat widget already
speaks (``POST /api/v1/webchat/landing``): inbound ``{session_id, message}`` and
outbound ``{session_id, response}`` — into the normalized message model. The host
owns the HTTP endpoint; this just translates.

The contract is extended (optional) for rich content: an inbound ``kind`` +
``media`` (url/mime) + ``reaction`` (emoji/target), and an outbound that can carry
``media`` and an audio URL — so the same widget can grow images/files/reactions.
"""

from __future__ import annotations

import hmac
import logging
from typing import Mapping, Optional

from cogno_gateway.markup import log_outbound_markup, to_channel_markup
from cogno_gateway.types import (
    ANIMATION_UNSUPPORTED,
    AnimationRef,
    InboundMessage,
    MediaRef,
    MessageKind,
    OutboundMessage,
    Reaction,
    SendResult,
    label_mention_token,
)

logger = logging.getLogger("cogno_gateway.web")


class WebChannel:
    """Bridges a host JSON chat endpoint to the normalized message model.

    ``send`` does not call out anywhere — it serializes the reply to the dict the
    host returns in the HTTP response. Stateless; safe to share across requests.
    """

    name = "web"

    def __init__(self, *, secret: str = "", require_secret: Optional[bool] = None) -> None:
        self._secret = secret
        # The reading of ``ChannelConfig.secret_required(default=False)``: ``None`` is "not said", and the
        # widget's own default is open; said, only the literal ``False`` leaves it open.
        self._require_secret = require_secret is not None and require_secret is not False
        if not secret:
            logger.warning("channel=web event=verify_open reason=no_secret_configured")

    def verify(self, *, headers: Mapping[str, str], body: bytes) -> bool:
        """Optional shared-secret check (e.g. an ``X-Webchat-Secret`` header). With
        no secret configured it is open (the host's auth/CORS guards the route) unless
        ``require_secret`` was set to anything but ``False``, in which case it fails closed.
        ``None`` is the same as leaving it out."""
        if not self._secret:
            if self._require_secret:
                logger.warning("channel=web event=verify_denied reason=secret_required")
                return False
            return True
        token = headers.get("x-webchat-secret") or headers.get("X-Webchat-Secret") or ""
        ok = hmac.compare_digest(token.encode(), self._secret.encode())
        if not ok:
            logger.warning("channel=web event=verify_failed reason=invalid_secret")
        return ok

    def parse_inbound(self, payload: dict) -> Optional[InboundMessage]:
        session_id = str(payload.get("session_id") or payload.get("sender") or "")
        if not session_id:
            return None
        message_id = str(payload.get("message_id", ""))
        raw_kind = str(payload.get("kind", "") or "").lower()

        # Reaction event
        react = payload.get("reaction")
        if react:
            return InboundMessage(
                channel=self.name, sender=session_id, kind=MessageKind.REACTION,
                message_id=message_id,
                reaction=Reaction(emoji=str(react.get("emoji", "")),
                                  target_message_id=str(react.get("target_message_id", ""))),
                raw=payload,
            )

        # Media event (image/audio/document/…)
        media = payload.get("media")
        if media:
            kind = _MEDIA_KINDS.get(raw_kind, MessageKind.DOCUMENT)
            return InboundMessage(
                channel=self.name, sender=session_id, kind=kind, message_id=message_id,
                text=str(payload.get("message", "") or ""),
                media=MediaRef(ref=str(media.get("ref", "") or media.get("url", "")),
                               mime=str(media.get("mime", "")), url=str(media.get("url", "")),
                               caption=str(media.get("caption", ""))),
                raw=payload,
            )

        # Plain text (the cogno-cloud-ui contract)
        text = str(payload.get("message", "") or "")
        if not text:
            return None
        return InboundMessage(
            channel=self.name, sender=session_id, kind=MessageKind.TEXT,
            message_id=message_id, text=text, raw=payload,
        )

    async def fetch_media(self, ref: MediaRef) -> bytes:
        raise NotImplementedError(
            "WebChannel media bytes are uploaded by the host's front-end; pass them "
            "directly rather than fetching by reference."
        )

    def mention_token(self, user_id: str, label: str = "") -> str:
        """The web widget has no group surface, so a mention is the plain ``label`` with no
        notification (the shared no-notify rule, ``label_mention_token``)."""
        return label_mention_token(user_id, label)

    async def send(self, recipient: str, message: OutboundMessage) -> SendResult:
        if message.mentions:
            # No group surface on the web widget; the text goes as-is, with no @-notification. Say
            # so, carrying no id (the log-policy mould).
            logger.warning("channel=web event=mentions_unsupported")
        if message.poll is not None:
            # The web widget has no poll surface; refuse rather than drop it (and emit nothing).
            return SendResult(ok=False, error="poll_unsupported")
        if any(isinstance(m, AnimationRef) for m in message.media):
            # The widget's dict has no animation field; refuse rather than send a plain link.
            return SendResult(ok=False, error=ANIMATION_UNSUPPORTED)
        # No outbound call — the host returns this dict in the HTTP response.
        _ = self.serialize(recipient, message)
        return SendResult(ok=True)

    async def send_typing(self, recipient: str, *, recording: bool = False) -> bool:
        """No typing surface: this channel's only outbound door is the dict the host returns in
        the HTTP response, so there is nothing to signal between requests. A no-op that makes no
        call and returns ``False`` — the signal a keepalive reads to stop looping."""
        return False

    def serialize(self, recipient: str, message: OutboundMessage) -> dict:
        """The JSON the host returns to the widget (``{session_id, response, …}``).

        The markup pass runs HERE and not in :meth:`send`, which returns without emitting
        anything: this dict is the web channel's only outbound door."""
        # The web cell strips the pair (the widget renders no markdown — see markup.py). The
        # record is written HERE and not in :meth:`send` for the same reason the conversion is:
        # this dict is the channel's only outbound door. A host that calls ``send`` AND then
        # ``serialize`` therefore logs twice — which is honest, because the conversion also ran
        # twice.
        response = to_channel_markup(message.text, self.name)
        log_outbound_markup(logger, "web", message.text, response)
        out: dict = {"session_id": recipient, "response": response}
        if message.media:
            out["media"] = [{"url": m.url or m.ref, "mime": m.mime, "caption": m.caption}
                            for m in message.media]
        if message.audio is not None:
            out["audio_format"] = message.audio_format
        if message.reaction:
            out["reaction"] = {"emoji": message.reaction.emoji,
                               "target_message_id": message.reaction.target_message_id}
        if message.buttons:
            out["buttons"] = [{"id": b.id, "title": b.title} for b in message.buttons]
        if message.list_menu is not None:
            out["list"] = {"button": message.list_menu.button,
                           "sections": [{"title": s.title,
                                         "rows": [{"id": r.id, "title": r.title} for r in s.rows]}
                                        for s in message.list_menu.sections]}
        return out


_MEDIA_KINDS = {
    "image": MessageKind.IMAGE,
    "audio": MessageKind.AUDIO,
    "video": MessageKind.VIDEO,
    "document": MessageKind.DOCUMENT,
    "sticker": MessageKind.STICKER,
}
