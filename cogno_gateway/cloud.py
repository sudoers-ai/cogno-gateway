"""
cogno_gateway.cloud — the official WhatsApp Cloud API channel (Meta Graph API).

The compliant, production WhatsApp adapter (vs the unofficial ``EvolutionChannel``).
Same ``Channel`` port; the host picks per tenant.

Reactive model fit: a user message opens a **24h customer-service window** in which
you reply **free-form** (text/media/reaction) for free. A **proactive** message
outside that window (e.g. an appointment reminder) must use a pre-approved
**template** — pass an ``OutboundMessage(template=Template(...))``. *Deciding*
free-form vs template (i.e. whether the window is open) is host policy; this
adapter supports both sends.

``ChannelConfig``: ``token`` = access token (Bearer), ``instance`` = phone number
id, ``secret`` = app secret (for the ``X-Hub-Signature-256`` HMAC),
``base_url`` = full Graph base override, ``extra["graph_version"]`` = Graph API
version (default ``v25.0``; ``base_url`` wins when both are set),
``extra["verify_token"]`` = the GET-subscription verify token.

BSUID / usernames (2026): message webhooks carry a business-scoped user id
(``messages[].from_user_id`` / ``contacts[].user_id``) and, once a user adopts a
WhatsApp username and hides their phone, ``messages[].from`` becomes conditional.
``parse_inbound`` surfaces the BSUID as ``InboundMessage.sender_user_id`` and
falls back to it for ``sender`` when the phone is absent — hosts should key
identity on the BSUID and treat the phone as enrichment.

Groups (Meta's Groups API): a message whose object carries a ``group_id`` is DROPPED at parse,
like every other adapter's group traffic — see ``WhatsAppCloudChannel._is_group``.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from typing import Mapping, Optional

import httpx

from cogno_gateway.chunker import split_message
from cogno_gateway.credential import header_credential
from cogno_gateway.failure import CALL_ERRORS, failure_detail, failure_status, without_text
from cogno_gateway.markup import log_outbound_markup, to_channel_markup
from cogno_gateway.net import build_async_client
from cogno_gateway.retry import post_with_retry
from cogno_gateway.ports import GatewayError
from cogno_gateway.types import (
    ANIMATION_UNSUPPORTED,
    AnimationRef,
    ButtonReply,
    ChannelConfig,
    InboundMessage,
    Location,
    MediaRef,
    MessageKind,
    OutboundMessage,
    Reaction,
    SendResult,
    image_mime,
    label_mention_token,
)

logger = logging.getLogger("cogno_gateway.cloud")

_DEFAULT_GRAPH_VERSION = "v25.0"
_GRAPH_HOST = "https://graph.facebook.com"
_TYPE_KINDS = {
    "image": MessageKind.IMAGE,
    "audio": MessageKind.AUDIO,
    "video": MessageKind.VIDEO,
    "document": MessageKind.DOCUMENT,
    "sticker": MessageKind.STICKER,
}


class WhatsAppCloudChannel:
    name = "whatsapp"

    def __init__(self, config: ChannelConfig) -> None:
        if not (config.token and config.instance):
            raise GatewayError(
                "WhatsAppCloudChannel requires config.token (access token) and "
                "config.instance (phone number id)")
        self._cfg = config
        version = str(config.extra.get("graph_version", "") or _DEFAULT_GRAPH_VERSION)
        self._base = (config.base_url or f"{_GRAPH_HOST}/{version}").rstrip("/")
        self._phone_id = config.instance
        if not config.secret:
            if config.secret_required(default=True):
                logger.warning(
                    "channel=whatsapp_cloud event=verify_fail_closed reason=no_secret_configured — "
                    "inbound is REJECTED by default without a webhook secret; configure one, "
                    "or pass require_secret=False to accept unverified inbound (dev/demo only)")
            else:
                logger.warning("channel=whatsapp_cloud event=verify_open reason=no_secret_configured")

    def _auth(self) -> dict:
        """The header every call carries. Raises ``CredentialError`` when a header cannot carry the token."""
        return {"Authorization": header_credential(self._cfg.token, scheme="Bearer")}

    def _headers(self) -> dict:
        return {**self._auth(), "Content-Type": "application/json"}

    # ── verify ────────────────────────────────────────────────────────
    def verify(self, *, headers: Mapping[str, str], body: bytes) -> bool:
        """HMAC-SHA256 check of the request body (``X-Hub-Signature-256``)."""
        if not self._cfg.secret:
            if self._cfg.secret_required(default=True):   # production: no app secret → reject forged deliveries
                logger.warning("channel=whatsapp_cloud event=verify_denied reason=secret_required — "
                               "configure a webhook secret, or pass require_secret=False to "
                               "accept unverified inbound (dev/demo only)")
                return False
            return True
        sig = headers.get("x-hub-signature-256") or headers.get("X-Hub-Signature-256") or ""
        expected = "sha256=" + hmac.new(self._cfg.secret.encode(), body, hashlib.sha256).hexdigest()
        # Compare as bytes: hmac.compare_digest on str operands raises TypeError if either is
        # non-ASCII, so a crafted signature header would crash verify() instead of returning False.
        ok = hmac.compare_digest(sig.encode("utf-8", "ignore"), expected.encode("ascii"))
        if not ok:
            logger.warning("channel=whatsapp_cloud event=verify_failed reason=hmac_mismatch")
        return ok

    def verify_subscription(self, *, mode: str, token: str, challenge: str) -> Optional[str]:
        """For the GET webhook handshake: returns ``challenge`` iff the token
        matches ``extra['verify_token']`` (else ``None`` → host returns 403)."""
        want = str(self._cfg.extra.get("verify_token", ""))
        if mode == "subscribe" and want and hmac.compare_digest(token.encode(), want.encode()):
            return challenge
        return None

    # ── parse inbound (Graph API webhook) ─────────────────────────────
    def parse_inbound(self, payload: dict) -> Optional[InboundMessage]:
        """The FIRST inbound message (back-compat). Prefer ``parse_batch`` — Meta batches
        multiple messages into one delivery under load, and this drops all but the first."""
        batch = self.parse_batch(payload)
        return batch[0] if batch else None

    def parse_batch(self, payload: dict) -> list[InboundMessage]:
        """ALL inbound messages in a Graph webhook delivery. Meta batches several messages
        (and several entries/changes) into one POST, so returning only the first silently loses
        the rest. A single malformed message is logged and skipped (never crashes the route —
        Meta redelivers on any non-200, so an unhandled parse error wedges the webhook)."""
        out: list[InboundMessage] = []
        for entry in payload.get("entry") or []:
            for change in (entry or {}).get("changes") or []:
                value = (change or {}).get("value") or {}
                for message in value.get("messages") or []:
                    try:
                        if self._is_group(message or {}):
                            continue  # 1:1 only — see _is_group
                        out.append(self._parse_message(message or {}, value))
                    except Exception:  # noqa: BLE001 — one bad message must not drop the batch
                        logger.warning("channel=whatsapp_cloud event=parse_message_failed")
        return out

    @staticmethod
    def _is_group(message: dict) -> bool:
        """Cogno is 1:1 by design — the Cloud mirror of Telegram's ``group``/``supergroup`` and
        Evolution's ``@g.us`` drop. Meta delivers a reply in a Groups-API group under the SAME
        ``messages`` webhook field as a 1:1 message and marks it only by a ``group_id`` in the
        message object, with ``from`` set to the PARTICIPANT. Read as 1:1, it ran a turn as that
        participant and the answer went to them in private.

        A ``group_id`` that names no group — absent, JSON ``null``, empty or blank — is the 1:1
        path: it is no group a reply could be addressed to, this module already reads a
        present-but-null field as absent, and dropping a real 1:1 message on a blank key would
        lose it with nobody told, where keeping it is what every message got before."""
        group_id = message.get("group_id")
        return group_id is not None and bool(str(group_id).strip())

    def _parse_message(self, message: dict, value: dict) -> InboundMessage:
        # BSUID (business-scoped user id): the stable identity key once usernames land.
        # `from` (the phone) is conditional for username users — fall back to the BSUID.
        contacts = value.get("contacts") or []
        contact = contacts[0] if contacts and isinstance(contacts[0], dict) else {}
        user_id = str(message.get("from_user_id", "") or contact.get("user_id", "") or "")
        sender = str(message.get("from", "") or user_id)
        message_id = str(message.get("id", ""))
        mtype = message.get("type", "")

        def mk(kind: MessageKind, *, text: str = "", media: Optional[MediaRef] = None,
               reaction: Optional[Reaction] = None, location: Optional[Location] = None,
               selection: Optional[ButtonReply] = None) -> InboundMessage:
            return InboundMessage(channel=self.name, sender=sender, sender_user_id=user_id,
                                  kind=kind, message_id=message_id, text=text, media=media,
                                  reaction=reaction, location=location, selection=selection,
                                  raw=message)

        # Every nested field uses ``... or {}`` (not ``.get(k, {})``): Meta sends a present-but-null
        # field as JSON null → ``.get`` returns None, and ``None.get(...)`` would raise.
        if mtype == "text":
            return mk(MessageKind.TEXT, text=(message.get("text") or {}).get("body", ""))
        if mtype == "interactive":
            inter = message.get("interactive") or {}
            sel = inter.get(inter.get("type", ""), {}) or {}
            return mk(MessageKind.INTERACTIVE, text=sel.get("title", ""),
                      selection=ButtonReply(id=str(sel.get("id", "")), title=sel.get("title", "")))
        if mtype == "button":   # template quick-reply button
            b = message.get("button") or {}
            return mk(MessageKind.INTERACTIVE, text=b.get("text", ""),
                      selection=ButtonReply(id=str(b.get("payload", "")), title=b.get("text", "")))
        if mtype == "reaction":
            r = message.get("reaction") or {}
            return mk(MessageKind.REACTION,
                      reaction=Reaction(emoji=r.get("emoji", ""),
                                        target_message_id=str(r.get("message_id", ""))))
        if mtype == "location":
            loc = message.get("location") or {}
            try:
                lat, lon = float(loc.get("latitude") or 0.0), float(loc.get("longitude") or 0.0)
            except (TypeError, ValueError):
                lat, lon = 0.0, 0.0
            return mk(MessageKind.LOCATION,
                      location=Location(latitude=lat, longitude=lon, name=loc.get("name", "")))
        if mtype in _TYPE_KINDS:
            sub = message.get(mtype) or {}
            return mk(_TYPE_KINDS[mtype], text=sub.get("caption", ""),
                      media=MediaRef(ref=str(sub.get("id", "")), mime=sub.get("mime_type", ""),
                                     filename=sub.get("filename", "")))
        return mk(MessageKind.UNKNOWN)

    # ── fetch media (media-id → url → bytes) ──────────────────────────
    async def fetch_media(self, ref: MediaRef) -> bytes:
        try:
            async with build_async_client(self._cfg) as client:
                meta = await client.get(f"{self._base}/{ref.ref}", headers=self._headers())
                meta.raise_for_status()
                url = meta.json().get("url", "")
                if not url:
                    raise GatewayError(f"Cloud API returned no media url for {ref.ref!r}")
                dl = await client.get(url, headers=self._auth())
                dl.raise_for_status()
                return dl.content
        except CALL_ERRORS as exc:
            failed = without_text(exc)
        raise failed

    # ── send ──────────────────────────────────────────────────────────
    async def send_typing(self, recipient: str, *, recording: bool = False) -> bool:
        """No typing indicator: the WhatsApp Cloud API's typing/read receipts are tied to a
        specific inbound message id and a business webhook is not given the contact's presence at
        all, so there is no cheap keepalive to send. A no-op that makes no call and returns
        ``False`` — the signal a keepalive reads to stop looping."""
        return False

    def mention_token(self, user_id: str, label: str = "") -> str:
        """The WhatsApp Cloud API has no group surface, so a mention is the plain ``label`` with no
        notification (the shared no-notify rule, ``label_mention_token``)."""
        return label_mention_token(user_id, label)

    async def send(self, recipient: str, message: OutboundMessage) -> SendResult:
        if message.mentions:
            # No group surface on the Cloud API; the text goes as-is, with no @-notification. Say
            # so, carrying no id (the log-policy mould).
            logger.warning("channel=whatsapp_cloud event=mentions_unsupported")
        if message.poll is not None:
            # The official WhatsApp Cloud API has no poll message type; refuse, no HTTP.
            return SendResult(ok=False, error="poll_unsupported")
        if any(isinstance(m, AnimationRef) for m in message.media):
            # No animation surface in this adapter; refuse, no HTTP, rather than send a still.
            return SendResult(ok=False, error=ANIMATION_UNSUPPORTED)
        ids: list[str] = []
        url = f"{self._base}/{self._phone_id}/messages"
        max_chars = self._cfg.max_chars or 600
        # See EvolutionChannel.send — same channel, same single-asterisk dialect, and the same
        # reason to convert before the chunker and before the interactive-body branches.
        text = to_channel_markup(message.text, self.name)
        # ``whatsapp_cloud`` and not ``self.name``: this module's every other line says
        # ``channel=whatsapp_cloud``, and it is the only thing in the record that tells this
        # adapter from Evolution's — both are ``name = "whatsapp"`` and share that cell of the
        # markup table.
        log_outbound_markup(logger, "whatsapp_cloud", message.text, text)
        async with build_async_client(self._cfg) as client:
            try:
                if message.template is not None:
                    ids.append(await self._post(client, url, self._template_body(recipient,
                                                                                 message.template)))
                if message.reaction:
                    await self._post(client, url, {
                        "messaging_product": "whatsapp", "to": recipient, "type": "reaction",
                        "reaction": {"message_id": message.reaction.target_message_id,
                                     "emoji": message.reaction.emoji}})
                if message.list_menu is not None:
                    ids.append(await self._post(client, url, {
                        "messaging_product": "whatsapp", "to": recipient, "type": "interactive",
                        "interactive": {"type": "list", "body": {"text": text or " "},
                                        "action": {"button": message.list_menu.button, "sections": [
                                            {"title": s.title,
                                             "rows": [{"id": r.id, "title": r.title} for r in s.rows]}
                                            for s in message.list_menu.sections]}}}))
                elif message.buttons:
                    ids.append(await self._post(client, url, {
                        "messaging_product": "whatsapp", "to": recipient, "type": "interactive",
                        "interactive": {"type": "button", "body": {"text": text or " "},
                                        "action": {"buttons": [
                                            {"type": "reply", "reply": {"id": b.id, "title": b.title}}
                                            for b in message.buttons]}}}))
                else:
                    for chunk in split_message(text, max_chars=max_chars):
                        ids.append(await self._post(client, url, {
                            "messaging_product": "whatsapp", "to": recipient, "type": "text",
                            "text": {"body": chunk}}))
                if message.audio is not None:
                    media_id = await self._upload_media(
                        client, message.audio, f"audio/{message.audio_format}",
                        f"voice.{message.audio_format}")
                    ids.append(await self._post(client, url, {
                        "messaging_product": "whatsapp", "to": recipient, "type": "audio",
                        "audio": {"id": media_id}}))
                for m in message.media:
                    kind = "image" if image_mime(m.mime) else "document"
                    ids.append(await self._post(client, url, {
                        "messaging_product": "whatsapp", "to": recipient, "type": kind,
                        kind: {"link": m.url or m.ref, "caption": m.caption}}))
            except CALL_ERRORS as exc:
                logger.warning("channel=whatsapp_cloud event=send_failed sent=%d error=%s status=%s",
                               len([i for i in ids if i]), type(exc).__name__, failure_status(exc))
                return SendResult(ok=False, message_ids=ids, error=failure_detail(exc))
        sent = [i for i in ids if i]
        logger.debug("channel=whatsapp_cloud event=message_sent chunks=%d ok=true", len(sent))
        return SendResult(ok=True, message_ids=sent)

    def _template_body(self, recipient: str, template) -> dict:
        components = []
        if template.params:
            components.append({"type": "body",
                               "parameters": [{"type": "text", "text": p} for p in template.params]})
        return {"messaging_product": "whatsapp", "to": recipient, "type": "template",
                "template": {"name": template.name, "language": {"code": template.lang},
                             "components": components}}

    async def _post(self, client: httpx.AsyncClient, url: str, body: dict) -> str:
        resp = await post_with_retry("whatsapp_cloud", client, url,
                                     headers=self._headers(), json=body)
        msgs = resp.json().get("messages", [])
        return str(msgs[0].get("id", "")) if msgs else ""

    async def _upload_media(self, client: httpx.AsyncClient, data: bytes, mime: str,
                            filename: str) -> str:
        resp = await post_with_retry(
            "whatsapp_cloud", client,
            f"{self._base}/{self._phone_id}/media",
            headers=self._auth(),
            data={"messaging_product": "whatsapp", "type": mime},
            files={"file": (filename, data, mime)})
        return str(resp.json().get("id", ""))
