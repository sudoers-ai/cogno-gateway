"""
cogno_gateway.ingress.capabilities — what a channel can show, fetch or react to.

Facts about providers that a host asks before it answers: will a button reach the screen, can this contact
be reached at all, does a tap carry an id of its own. Each has one definition here, over the one table of
provider names (:data:`cogno_gateway.ingress.ids.PROVIDER_FAMILY`), so two callers cannot disagree.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from cogno_gateway.ingress.ids import CLOUD_API_PROVIDERS, PROVIDER_FAMILY, channel_family, is_cloud_api

__all__ = [
    "CARD_ID_CHANNELS",
    "CHANNEL_DISPLAY_NAMES",
    "CHANNEL_UNKNOWN",
    "MEDIA_CAPABLE_CHANNELS",
    "channel_display_name",
    "channel_reachable",
    "extension_for_mime",
    "is_group_join",
    "is_membership",
    "proof_is_a_header",
    "provider_inlines_webhook_media",
    "reaction_recipient",
    "reacts",
    "renders_buttons",
    "was_forwarded",
]

#: Channels where a tap reports the id of the BOT's card and not one of its own, so every tap on one card
#: shares it. The payload has to go into the dedup key (``variant`` of :func:`cogno_gateway.dedup_key`).
CARD_ID_CHANNELS = frozenset({"telegram"})

#: Channels whose provider fetches a media URL and hosts the file itself. The web widget is the browser:
#: no server on that side fetches anything.
MEDIA_CAPABLE_CHANNELS = frozenset({"whatsapp", "telegram"})

#: The channel a contact lives on, as a person says it.
CHANNEL_DISPLAY_NAMES = {"whatsapp": "WhatsApp", "telegram": "Telegram", "web": "Web"}
#: What :func:`channel_display_name` answers for a contact with no channel recorded.
CHANNEL_UNKNOWN = "channel unknown"

_EXTENSIONS = {"image/jpeg": ".jpg", "image/jpg": ".jpg", "image/png": ".png", "image/webp": ".webp"}

#: The unofficial WhatsApp API by the names that cannot mean another: a bare ``whatsapp`` is left out.
_EVOLUTION_NAMES = frozenset(name for name, family in PROVIDER_FAMILY.items()
                             if family == "whatsapp" and name not in CLOUD_API_PROVIDERS)


def _name(value: str) -> str:
    return (value or "").strip().lower()


def channel_display_name(identity: Any) -> str:
    """The channel recorded on a contact (``extra["provider"]``), as a person says it."""
    family = channel_family(str((getattr(identity, "extra", None) or {}).get("provider", "") or ""))
    if not family:
        return CHANNEL_UNKNOWN
    return CHANNEL_DISPLAY_NAMES.get(family, family.capitalize())


def channel_reachable(contact_provider: str, tenant_providers: "Sequence[str]") -> bool:
    """Whether a contact stamped ``contact_provider`` can be written to over these channels.

    The answer of :meth:`cogno_gateway.ingress.registry.ChannelRegistry.for_provider`, asked without a
    registry. ONE channel reaches every contact, whatever the stamp says, because there is nowhere else a
    message could go. What counts is channels, not families: with two WhatsApp adapters the stamp decides
    again."""
    live = [p for p in tenant_providers if p]
    if len(live) < 2:
        return bool(live)
    return channel_family(contact_provider) in {channel_family(p) for p in live}


def renders_buttons(channel_name: str, provider: str) -> bool:
    """Whether native buttons reach the person's screen.

    On WhatsApp only the Cloud API shows them. Through a linked-device client the interactive message is
    accepted, and even acknowledged, and the phone shows nothing: the send succeeds, so no error tells the
    host to fall back to text."""
    return _name(channel_name) != "whatsapp" or is_cloud_api(provider)


def provider_inlines_webhook_media(provider: str) -> bool:
    """Whether this provider puts the media itself, in base64, inside the webhook, so its body needs a larger
    cap. Only the unofficial WhatsApp API does. An unknown or blank provider answers ``False``: it keeps the
    small one."""
    return channel_family(provider) == "whatsapp" and not is_cloud_api(provider)


def proof_is_a_header(provider: str) -> bool:
    """Whether this provider proves a delivery by a secret in a HEADER: Telegram, the web widget, and the
    unofficial WhatsApp API by any of its names. Then a wrong one is refused before the body is read, with
    ``channel.verify(headers=headers, body=b"")``.

    ``False`` for the Cloud API, which signs the BODY, and for a provider nobody knows: their body is read
    first, under its cap, and verified after."""
    return channel_family(provider) in ("telegram", "web") or provider_inlines_webhook_media(provider)


def reacts(channel_name: str, provider: str, *, group: bool) -> bool:
    """Whether an answer may be an emoji reaction here. Telegram, and WhatsApp through Evolution by a name
    that says so; a group takes one too, since :class:`~cogno_gateway.types.Reaction` names the author. Not
    the Cloud API, and not the web widget, where a reaction reaches no screen."""
    name = _name(channel_name)
    return name == "telegram" or (name == "whatsapp" and _name(provider) in _EVOLUTION_NAMES)


def reaction_recipient(channel_name: str, sender: str) -> str:
    """Who a reaction is addressed to. Evolution wants a JID there, so the bare digits of a WhatsApp contact
    get their domain back; any other id is passed as it is."""
    if _name(channel_name) == "whatsapp" and (sender or "").isdigit():
        return f"{sender}@s.whatsapp.net"
    return sender


def extension_for_mime(mime: str) -> str:
    """The file extension of an image's type, ``.jpg`` for one that is not known."""
    return _EXTENSIONS.get(str(mime or "").lower().split(";")[0].strip(), ".jpg")


# ── events that are nobody's message ──────────────────────────────────────────────────
def _kind(msg: Any) -> str:
    kind = getattr(msg, "kind", None)
    return str(getattr(kind, "value", kind))


def is_membership(msg: Any) -> bool:
    """THIS bot joined or left a room (``MessageKind.MEMBERSHIP``)."""
    return (_kind(msg) == "membership"
            and getattr(getattr(msg, "membership", None), "status", None) in ("joined", "left"))


def is_group_join(msg: Any) -> bool:
    """Somebody else joined a room (``MessageKind.GROUP_JOIN``), and the event says who."""
    return _kind(msg) == "group_join" and bool(getattr(getattr(msg, "group_join", None), "members", ()))


# ── what a message says about itself ──────────────────────────────────────────────────
#: Where each provider says that a message was passed on: in the ``contextInfo`` of a WhatsApp message, in the
#: ``context`` of a Cloud API one, and beside the text on Telegram.
_FORWARDED_IN_CONTEXT = ("isForwarded", "forwardingScore", "forwarded", "frequently_forwarded")
_FORWARDED_ON_TELEGRAM = ("forward_origin", "forward_date", "forward_from", "forward_from_chat",
                          "forward_sender_name")


def was_forwarded(msg: Any) -> bool:
    """Did the provider mark this message as passed on: written before, and maybe by somebody else?

    Read off the payload the provider sent (``InboundMessage.raw``). That object is not ours, so whatever in
    it is not as expected is "no mark", never an error."""
    try:
        raw = msg.raw
        if not isinstance(raw, Mapping):
            return False
        inner = raw.get("message")
        parts = inner.values() if isinstance(inner, Mapping) else ()
        contexts = [raw.get("contextInfo"), raw.get("context"),
                    *(part.get("contextInfo") for part in parts if isinstance(part, Mapping))]
        return (any(raw.get(key) for key in _FORWARDED_ON_TELEGRAM)
                or any(one.get(key) for one in contexts if isinstance(one, Mapping)
                       for key in _FORWARDED_IN_CONTEXT))
    except Exception:  # noqa: BLE001 — see above
        return False
