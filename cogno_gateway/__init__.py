"""
cogno-gateway — the messaging transport edge of the Cogno stack.

The sibling of cogno-vox (audio edge): where vox converts audio ⇆ text, gateway
converts **channel messages ⇆ a normalized model**. Pure transport behind a
``Channel`` port + httpx adapters (Telegram, WhatsApp/Evolution, Web) — it never
orchestrates the pipeline, reads a DB, or runs an HTTP server. The host owns the
endpoint and wires parsed messages into cognition (and cogno-vox for audio).

    webhook → verify + parse_inbound → [audio? fetch_media → vox STT] → pipeline
            → reply → [vox TTS] → send
"""

from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _dist_version

try:
    __version__ = _dist_version("cogno-gateway")
except PackageNotFoundError:  # source tree without an installed dist (e.g. vendored checkout)
    __version__ = "0.0.0"


from cogno_gateway.types import (
    Button,
    ButtonReply,
    ChannelConfig,
    ANIMATION_UNSUPPORTED,
    AnimationRef,
    IMAGE_MIMES,
    InboundMessage,
    GroupJoin,
    JoinedMember,
    ListMenu,
    ListSection,
    Location,
    MEMBERSHIP_JOINED,
    MEMBERSHIP_LEFT,
    MAX_MENTIONS,
    MediaRef,
    animation_kind,
    image_mime,
    Membership,
    Mention,
    MessageKind,
    OutboundMessage,
    OwnMessage,
    Poll,
    PollVote,
    PresenceEvent,
    Reaction,
    SendResult,
    Template,
)
from cogno_gateway.ports import Channel, GatewayError, PresenceAwareChannel
from cogno_gateway.pacing import ChunkPacing
from cogno_gateway.chunker import split_message
from cogno_gateway.dedup import dedup_key
from cogno_gateway.markup import tables_to_lists, to_channel_markup
from cogno_gateway.net import (
    FamilyFallbackBackend,
    FamilyFallbackTransport,
    build_async_client,
)
from cogno_gateway.web import WebChannel
from cogno_gateway.telegram import TelegramChannel
from cogno_gateway.evolution import EvolutionChannel
from cogno_gateway.cloud import WhatsAppCloudChannel
from cogno_gateway.factory import create_channel
from cogno_gateway.options import options_to_message, user_input
from cogno_gateway.telegram_provisioning import (
    NullTelegramRegistrar,
    TelegramWebhookRegistrar,
    build_telegram_registrar,
)
from cogno_gateway.provisioning import (
    DEFAULT_INSTANCE_TEMPLATE,
    DEFAULT_WEBHOOK_PATH_TEMPLATE,
    EVOLUTION_WEBHOOK_EVENTS,
    EvolutionWhatsAppProvisioner,
    InMemoryWhatsAppProvisioner,
    WhatsAppConnection,
    WhatsAppProvisioner,
    WhatsAppStatus,
    evolution_webhook_payload,
)

__all__ = [
    "MessageKind",
    "InboundMessage",
    "OutboundMessage",
    "OwnMessage",
    "MediaRef",
    "ANIMATION_UNSUPPORTED",
    "AnimationRef",
    "animation_kind",
    "IMAGE_MIMES",
    "image_mime",
    "PresenceEvent",
    "Reaction",
    "Membership",
    "GroupJoin",
    "JoinedMember",
    "Mention",
    "MAX_MENTIONS",
    "MEMBERSHIP_JOINED",
    "MEMBERSHIP_LEFT",
    "Location",
    "Button",
    "ButtonReply",
    "ListSection",
    "ListMenu",
    "Poll",
    "PollVote",
    "Template",
    "ChannelConfig",
    "ChunkPacing",
    "SendResult",
    "Channel",
    "PresenceAwareChannel",
    "GatewayError",
    "split_message",
    "dedup_key",
    "tables_to_lists",
    "to_channel_markup",
    "build_async_client",
    "FamilyFallbackBackend",
    "FamilyFallbackTransport",
    "WebChannel",
    "TelegramChannel",
    "EvolutionChannel",
    "WhatsAppCloudChannel",
    "create_channel",
    "options_to_message",
    "user_input",
    "WhatsAppProvisioner",
    "InMemoryWhatsAppProvisioner",
    "EvolutionWhatsAppProvisioner",
    "WhatsAppConnection",
    "WhatsAppStatus",
    "evolution_webhook_payload",
    "EVOLUTION_WEBHOOK_EVENTS",
    "DEFAULT_INSTANCE_TEMPLATE",
    "DEFAULT_WEBHOOK_PATH_TEMPLATE",
    "TelegramWebhookRegistrar",
    "NullTelegramRegistrar",
    "build_telegram_registrar",
]
