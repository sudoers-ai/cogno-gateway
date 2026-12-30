"""
cogno_gateway.ingress.registry — which company and which channel a webhook key opens.

One process serves many tenants, and the key in the webhook's path is what says whose a delivery is.
:class:`ChannelRegistry` keeps that map in memory: filled at start-up and kept current by
:mod:`cogno_gateway.ingress.factory`.

**A key that two channels claim opens for neither.** Nobody here can tell which of them a delivery is for, and
the order the rows were read in is no answer. Both claims are kept, the log says so once, and the key opens
again when one claim is left. A blank key and a blank tenant are refused.

**A channel that is enabled and not live is remembered** (:meth:`ChannelRegistry.left_out`). The people of that
channel are still there, and their ids mean somebody else on the tenant's other one.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Iterator, Optional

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

    A channel here is one provider of one tenant, as in the stored rows. What the registry answers depends on
    the claims it holds and never on the order they came in.

    ``digest`` writes a tenant or a key in this module's log lines; without one they say ``-``."""

    def __init__(self, *, digest: "Optional[Digest]" = None) -> None:
        # Looked up by the digest of the key, so the time a lookup takes is not about the key's own text.
        # Under it, every (tenant, provider) that claims the key, with its channel when that one is live.
        self._claims: "dict[bytes, dict[tuple[str, str], Optional[RegisteredChannel]]]" = {}
        # The enabled channels that have no key to claim.
        self._keyless: "set[tuple[str, str]]" = set()
        self._digest = digest
        #: Held by a sync while it reads the stored rows and registers them, so an older reading is never
        #: registered over a newer one.
        self.syncing = asyncio.Lock()

    def tenant_sha(self, tenant_id: str) -> str:
        """How a tenant is written in a log line."""
        return log_sha(tenant_id, self._digest)

    def claim(self, key: str, tenant_id: str, provider: str = "") -> bool:
        """Say that this channel holds ``key``, before there is anything to open. Whether it is the only one
        that says so.

        A row whose adapter cannot be built still claims its key: the provider delivers there. Raises
        ``ValueError`` for a blank key or tenant."""
        if is_blank(key):
            raise ValueError("channel key must be non-empty")
        if is_blank(tenant_id):
            raise ValueError("a channel needs a tenant")
        claims = self._claims.setdefault(key_digest(key), {})
        known = len(claims)
        claims.setdefault((tenant_id, (provider or "").lower()), None)
        if 1 < len(claims) != known:
            logger.warning("event=webhook_key_claimed_twice key_sha=%s claims=%d tenant_sha=%s error=%s",
                           log_sha(key, self._digest), len(claims),
                           ",".join(sorted({self.tenant_sha(tenant) for tenant, _ in claims})),
                           WebhookKeyCollision.__name__)
        return len(claims) == 1

    def register(self, key: str, tenant_id: str, channel: Channel,
                 provider: str = "") -> RegisteredChannel:
        """Open the door ``key`` for this tenant's channel. The same tenant and provider may register it
        again, and the new channel replaces the old.

        A provider is its name in lower case, so ``whatsapp_evo`` and ``WhatsApp_Evo`` are one channel. Two
        stored rows that differ only by that and hold the same key are not a collision: the last one registered
        answers, and no line says so.

        Raises ``ValueError`` for a blank key or tenant, and :class:`WebhookKeyCollision` for a key another
        channel claims too. The claim is kept, so from then on the key opens for nobody."""
        alone = self.claim(key, tenant_id, provider)
        entry = RegisteredChannel(key=key, tenant_id=tenant_id, channel=channel,
                                  provider=(provider or "").lower())
        self._claims[key_digest(key)][(tenant_id, entry.provider)] = entry
        self._keyless.discard((tenant_id, entry.provider))
        if not alone:
            raise WebhookKeyCollision("another channel claims this webhook key")
        return entry

    def leave_out(self, tenant_id: str, provider: str = "") -> None:
        """Say that this channel is enabled and has no key, so nobody can deliver to it. One that has a key says
        so by its claim. :meth:`withdraw` takes it back, and so does registering the channel. Raises
        ``ValueError`` for a blank tenant."""
        if is_blank(tenant_id):
            raise ValueError("a channel needs a tenant")
        self._keyless.add((tenant_id, (provider or "").lower()))

    def left_out(self) -> "list[tuple[str, str]]":
        """``(tenant, provider)`` of every channel that is enabled and not live: its row has no key, its adapter
        was not built, another channel claims its key too, or a sync is reading its rows. For an alert to
        whoever runs the process, and for :meth:`for_provider`."""
        waiting = {who for claims in self._claims.values() for who, entry in claims.items()
                   if entry is None or len(claims) > 1}
        return sorted(self._keyless | waiting)

    def unregister(self, key: str) -> bool:
        """Close the door ``key`` at once. Whether there was one.

        A key that two channels claim has none, and nothing changes: :meth:`withdraw` takes one claim back."""
        entry = self._behind(key)
        if entry is None:
            return False
        del self._claims[key_digest(key)]
        return True

    def close(self, tenant_id: str, family: str) -> None:
        """Close at once every door of a tenant's channels of ``family``
        (:func:`~cogno_gateway.ingress.ids.channel_family`). Their claims stay, so meanwhile none of those
        keys opens for somebody else."""
        for claims in self._claims.values():
            for tenant, provider in claims:
                if tenant == tenant_id and channel_family(provider) == family:
                    claims[(tenant, provider)] = None

    def withdraw(self, tenant_id: str, family: str) -> None:
        """Take back every claim of a tenant's channels of ``family``. A key that is left with one claim
        opens for that one."""
        for sha, claims in list(self._claims.items()):
            for tenant, provider in list(claims):
                if tenant == tenant_id and channel_family(provider) == family:
                    del claims[(tenant, provider)]
            if not claims:
                del self._claims[sha]
        self._keyless = {(tenant, provider) for tenant, provider in self._keyless
                         if tenant != tenant_id or channel_family(provider) != family}

    def _behind(self, key: str) -> Optional[RegisteredChannel]:
        """The live channel of the only claim on ``key``."""
        claims = {} if is_blank(key) else self._claims.get(key_digest(key), {})
        return next(iter(claims.values())) if len(claims) == 1 else None

    def _live(self) -> "Iterator[RegisteredChannel]":
        for claims in self._claims.values():
            for entry in claims.values():
                if entry is not None and len(claims) == 1:
                    yield entry

    def get(self, key: str) -> Optional[RegisteredChannel]:
        """The channel a delivery's key opens, or ``None``: nobody claims it, or two channels do."""
        entry = self._behind(key)
        return entry if entry is not None and same_webhook_key(entry.key, key) else None

    def all_for_tenant(self, tenant_id: str) -> "list[RegisteredChannel]":
        """Every live channel of a tenant, in the order they were registered. One whose key is claimed twice
        is not live."""
        return [r for r in self._live() if r.tenant_id == tenant_id]

    def for_tenant(self, tenant_id: str) -> Optional[RegisteredChannel]:
        """The tenant's first channel, for a contact whose channel was never recorded. For one whose channel
        is known use :meth:`for_provider`: this one does not ask where the contact is."""
        return next(iter(self.all_for_tenant(tenant_id)), None)

    def for_provider(self, tenant_id: str, provider: str) -> Optional[RegisteredChannel]:
        """The tenant's channel on which a contact stamped ``provider`` lives.

        The stamp is a hint, written by several hands. With ONE channel it does not matter: there is nowhere
        else to send. Except when it names another channel of the tenant that is enabled and not live
        (:meth:`left_out`): the contact is on that one, and on this one their id is a stranger's, so it is
        ``None``. With several it is all there is to choose by, so a stamp that names none of them gives
        ``None``: guessing would hand a phone number to a bot that cannot reach it. Two WhatsApp adapters at
        once (a migration) give the official one, and a line in the log."""
        live = self.all_for_tenant(tenant_id)
        if not live:
            return None
        want = channel_family(provider)
        if len(live) == 1:
            elsewhere = {channel_family(name) for tenant, name in self.left_out() if tenant == tenant_id}
            here = channel_family(getattr(live[0].channel, "name", ""))
            return None if want in elsewhere and want != here else live[0]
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
        return [r.key for r in self._live()]
