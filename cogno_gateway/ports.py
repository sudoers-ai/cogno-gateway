"""
cogno_gateway.ports — the channel transport contract.

A ``Channel`` is pure transport: it verifies an inbound webhook, parses the
provider payload into an ``InboundMessage``, fetches referenced media bytes, and
sends an ``OutboundMessage`` back. It does **not** orchestrate the pipeline,
read a database, or run an HTTP server — the host owns the endpoint and wires the
parsed message into cognition (and cogno-vox for audio).
"""

from __future__ import annotations

from typing import Mapping, Optional, Protocol, runtime_checkable

from cogno_gateway.types import (
    InboundMessage,
    MediaRef,
    OutboundMessage,
    PresenceEvent,
    SendResult,
)


class GatewayError(Exception):
    """Base class for transport errors raised by channel adapters."""


@runtime_checkable
class Channel(Protocol):
    """A messaging channel adapter (Telegram / WhatsApp / Web / …)."""

    name: str

    def verify(self, *, headers: Mapping[str, str], body: bytes) -> bool:
        """True if the inbound webhook is authentic (signature/secret check).
        Fail-closed: a host should reject when this returns False."""

    def parse_inbound(self, payload: dict) -> Optional[InboundMessage]:
        """Normalize a provider payload → ``InboundMessage`` (or ``None`` to
        ignore it, e.g. a bot's own echo / an unsupported event)."""

    async def fetch_media(self, ref: MediaRef) -> bytes:
        """Download the bytes for a media reference (file id / URL)."""

    async def send(self, recipient: str, message: OutboundMessage) -> SendResult:
        """Send a reply to ``recipient`` (chat id / remoteJid / session id)."""

    async def send_typing(self, recipient: str, *, recording: bool = False) -> bool:
        """Tell ``recipient`` the bot is producing a reply — the "typing…" indicator — and
        return whether a signal was actually sent.

        Best-effort and ephemeral, the OUTBOUND twin of :class:`PresenceAwareChannel`'s inbound
        ``parse_presence``: a host calls it on a loop while a turn runs so the contact sees
        activity, and the provider auto-expires the indicator a few seconds after the last call.
        It is deliberately NOT a message — it has no id, is never chunked, never retried and never
        part of ``SendResult`` — so a failure costs nothing and must never raise: a transport
        error is swallowed and reported as ``False``, exactly as a channel that has no typing
        surface at all returns ``False`` without a call. ``True`` means a provider call was made.

        A channel that cannot show typing (the web widget, the WhatsApp Cloud API) is a no-op that
        returns ``False`` — the signal the caller reads to stop looping. ``recording`` asks for the
        "recording audio" variant instead, where the channel distinguishes it; a channel that does
        not treats it the same as typing."""

    def mention_token(self, user_id: str, label: str = "") -> str:
        """How an @-mention of ``user_id`` APPEARS in this channel's text — the single place that
        rule lives, so a host composes a group reply with it and never writes an ``@`` by hand.

        ``label`` is the member's display name, shown as-is by a channel that cannot notify a
        mention (every channel but Evolution today). On ``EvolutionChannel`` a mentionable id yields
        ``"@" + <digits>``, which WhatsApp renders on each phone as the contact's own name."""


@runtime_checkable
class PresenceAwareChannel(Protocol):
    """A channel whose provider ALSO reports whether the contact is producing input.

    Deliberately a **separate, optional** Protocol rather than a method on :class:`Channel`,
    for the same reason ``ToolCallingBackend`` is separate from ``LLMBackend`` in
    cogno-synapse: most channels cannot satisfy it and should not have to pretend. A host
    probes with ``isinstance(channel, PresenceAwareChannel)`` and simply gets less signal from
    the ones that fail the check — no capability flags, no stubs returning None forever.

    Who can satisfy it, and why the list is short:

    * **Evolution / Baileys (WhatsApp)** — yes, via ``presence.update``, and only when the
      host subscribes to ``PRESENCE_UPDATE`` on the webhook.
    * **Telegram** — no. The Bot API has no update type for a *user* typing; ``sendChatAction``
      is bot→user only. There is nothing to parse.
    * **WhatsApp Cloud (Meta)** — no. Presence is not delivered to business webhooks.
    * **Web** — it is our own UI, so it could emit one; not built.
    """

    name: str

    def parse_presence(self, payload: dict) -> Optional[PresenceEvent]:
        """Provider payload → ``PresenceEvent``, or ``None`` when it is not one.

        A payload is either a message or a presence update, never both, so this is a sibling
        of ``parse_inbound`` and not a replacement: a host calls ``parse_inbound`` first and
        falls through to this one."""
