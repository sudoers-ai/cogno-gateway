"""
cogno_gateway.ingress.registry — which company and which channel a webhook key opens.

One process serves many tenants, and the key in the webhook's path is what says whose a delivery is.
:class:`ChannelRegistry` keeps that map in memory: filled at start-up and kept current by
:mod:`cogno_gateway.ingress.factory`.

**A key has one owner.** Registering it for a second tenant raises, because the first one's messages would
then be answered by the second. A blank key and a blank tenant are refused for the same reason.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Optional

from cogno_gateway.ingress.ids import Digest, channel_family, is_cloud_api, log_name, log_sha
from cogno_gateway.ingress.webhook_keys import (
    WebhookKeyCollision,
    is_blank,
    key_digest,
    same_webhook_key,
)
from cogno_gateway.ports import Channel

__all__ = ["ChannelRegistry", "RegisteredChannel"]

logger = logging.getLogger(__name__)


@dataclass
class RegisteredChannel:
    """A live channel of one tenant. The key is a credential and the adapter holds the others, so neither is
    in the ``repr``."""

    key: str = field(repr=False)
    tenant_id: str
    channel: Channel = field(repr=False)
    #: The configured provider in lower case (``whatsapp_evo``). Not ``channel.name``, the family: both
    #: WhatsApp adapters are called ``whatsapp``, and this is what tells them apart.
    provider: str = ""


class ChannelRegistry:
    """Webhook key → :class:`RegisteredChannel`, for one process.

    ``digest`` writes a tenant in this module's log lines; without one they say ``-``."""

    def __init__(self, *, digest: "Optional[Digest]" = None) -> None:
        # Looked up by the digest of the key, so the time a lookup takes is not about the key's own text.
        self._by_digest: "dict[bytes, RegisteredChannel]" = {}
        self._digest = digest
        #: Held by a sync while it reads the stored rows and registers them, so an older reading is never
        #: registered over a newer one.
        self.syncing = asyncio.Lock()

    def tenant_sha(self, tenant_id: str) -> str:
        """How a tenant is written in a log line."""
        return log_sha(tenant_id, self._digest)

    def register(self, key: str, tenant_id: str, channel: Channel, provider: str = "", *,
                 allow_key_takeover: bool = False) -> RegisteredChannel:
        """Open the door ``key`` for this tenant's channel. The same tenant may register it again, and the
        new channel replaces the old.

        Raises ``ValueError`` for a blank key or tenant and :class:`WebhookKeyCollision` for a key that is
        another tenant's. ``allow_key_takeover=True`` gives it to the last one that asks, who from then on
        receives the other's deliveries."""
        if is_blank(key):
            raise ValueError("channel key must be non-empty")
        if is_blank(tenant_id):
            raise ValueError("a channel needs a tenant")
        held = self._by_digest.get(key_digest(key))
        if held is not None and held.tenant_id != tenant_id and allow_key_takeover is not True:
            raise WebhookKeyCollision("this webhook key belongs to another tenant")
        entry = RegisteredChannel(key=key, tenant_id=tenant_id, channel=channel,
                                  provider=(provider or "").lower())
        self._by_digest[key_digest(key)] = entry
        return entry

    def unregister(self, key: str) -> bool:
        """Close the door ``key`` at once. Whether there was one."""
        return not is_blank(key) and self._by_digest.pop(key_digest(key), None) is not None

    def get(self, key: str) -> Optional[RegisteredChannel]:
        """The channel a delivery's key opens, or ``None``."""
        if is_blank(key):
            return None
        entry = self._by_digest.get(key_digest(key))
        return entry if entry is not None and same_webhook_key(entry.key, key) else None

    def all_for_tenant(self, tenant_id: str) -> "list[RegisteredChannel]":
        """Every live channel of a tenant, in the order they were registered."""
        return [r for r in self._by_digest.values() if r.tenant_id == tenant_id]

    def for_tenant(self, tenant_id: str) -> Optional[RegisteredChannel]:
        """The tenant's first channel, for a contact whose channel was never recorded. For one whose channel
        is known use :meth:`for_provider`: this one does not ask where the contact is."""
        return next(iter(self.all_for_tenant(tenant_id)), None)

    def for_provider(self, tenant_id: str, provider: str) -> Optional[RegisteredChannel]:
        """The tenant's channel on which a contact stamped ``provider`` lives.

        The stamp is a hint, written by several hands. With ONE channel it does not matter: there is nowhere
        else to send. With several it is all there is to choose by, so a stamp that names none of them gives
        ``None``: guessing would hand a phone number to a bot that cannot reach it. Two WhatsApp adapters at
        once (a migration) give the official one, and a line in the log."""
        live = self.all_for_tenant(tenant_id)
        if len(live) < 2:
            return live[0] if live else None
        want = channel_family(provider)
        if not want:
            return None
        hits = [r for r in live if channel_family(getattr(r.channel, "name", "")) == want]
        if len(hits) > 1:
            logger.warning("event=channel_provider_ambiguous tenant_sha=%s family=%s candidates=%d",
                           self.tenant_sha(tenant_id), log_name(want), len(hits))
            return next((r for r in hits if is_cloud_api(r.provider)), hits[0])
        return hits[0] if hits else None

    def keys(self) -> "list[str]":
        """Every live key, in the order they were registered. They are credentials: not for a log."""
        return [r.key for r in self._by_digest.values()]
