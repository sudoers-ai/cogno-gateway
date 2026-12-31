"""
cogno_gateway.ingress.factory — from a stored row to a live channel.

:func:`build_channel` makes the adapter one row describes. :func:`build_registry` does it for every enabled
row when a process starts, and :func:`sync_channel` for one tenant when somebody saves, disables or re-keys a
channel, so a change is live at once and not at the next start.

**What this module refuses unless told otherwise:**

* a channel with no secret is built and rejects every delivery. Anybody who learns its address could
  otherwise write as any contact. ``allow_unverified`` names the providers that may run without one. A secret
  that was given and has nothing in it is not that: its channel rejects every delivery too, whatever is allowed;
* credentials that cannot be read are an error, not a channel with nothing in it;
* an address typed into a row is only called through the guard the host passes, a function of its own over
  :meth:`cogno_gateway.outbound_address.OutboundGuard.guarded_channel_class`.

One bad row never stops the others: it is left out, with a line in the log that says the provider and the
exception's class.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Awaitable, Callable, Collection, Optional, Protocol

from cogno_gateway.cloud import WhatsAppCloudChannel
from cogno_gateway.evolution import EvolutionChannel
from cogno_gateway.ingress.ids import CLOUD_API_PROVIDERS, Digest, channel_family, log_name, log_sha
from cogno_gateway.ingress.registry import ChannelRegistry
from cogno_gateway.ingress.stored import ChannelConfigStore, StoredChannelConfig
from cogno_gateway.ingress.webhook_keys import is_blank
from cogno_gateway.outbound_address import PUBLIC_ONLY_KEY
from cogno_gateway.pacing import ChunkPacing
from cogno_gateway.ports import Channel, GatewayError
from cogno_gateway.telegram import TelegramChannel
from cogno_gateway.types import ChannelConfig
from cogno_gateway.web import WebChannel

__all__ = [
    "KNOWN_PROVIDERS",
    "ChannelChangeRef",
    "UnguardedAddress",
    "UnreadableCredentials",
    "build_channel",
    "build_registry",
    "register_row",
    "sync_channel",
]

logger = logging.getLogger(__name__)

#: The names that build the unofficial WhatsApp API's adapter.
_EVOLUTION = frozenset({"whatsapp_evo", "whatsapp", "evolution"})
#: Every provider name :func:`build_channel` accepts.
KNOWN_PROVIDERS = frozenset({"telegram", "web"}) | CLOUD_API_PROVIDERS | _EVOLUTION

#: ``(stored row) -> adapter``, or ``None`` when there is none for it.
Build = Callable[[StoredChannelConfig], "Optional[Channel]"]
#: ``(adapter, tenant_id) -> adapter``: a layer a host puts around every live channel.
Wrap = Callable[[Channel, str], "Optional[Channel]"]


class UnreadableCredentials(GatewayError):
    """The stored credentials are not a JSON object of texts. Never quotes them."""


class UnguardedAddress(GatewayError):
    """A row names an address, and no guard was given to call it through."""


class GuardedClass(Protocol):
    """``cls`` with its calls held to the host's rule on where a server may connect."""

    def __call__(self, cls: Any, *, public_only: bool, tenant_id: str) -> Any:
        ...


def _json_object(blob: Any) -> "Optional[dict[str, Any]]":
    """``blob`` as a JSON object, or ``None``. The parser's error is dropped here and nothing is raised in its
    place: it holds the whole document, and whatever is raised in a handler keeps it."""
    try:
        read = json.loads(blob or "{}")
    except (ValueError, TypeError, RecursionError):
        return None
    return read if isinstance(read, dict) else None


def _credentials(blob: Any, unreadable_as_empty: bool) -> "dict[str, Any]":
    """The row's credentials. The four texts an adapter reads are checked: a number where a secret should be
    would fail on every delivery instead of here.

    What it refuses is forgotten before the error is raised: the traceback keeps this frame, and a collector
    that records the variables of each one would show them."""
    creds = _json_object(blob)
    del blob
    if creds is None:
        if unreadable_as_empty is True:
            return {}
        raise UnreadableCredentials("the stored credentials cannot be read")
    if unreadable_as_empty is not True:
        for name in ("token", "base_url", "instance", "secret"):
            if creds.get(name) is None:
                creds.pop(name, None)
            elif not isinstance(creds[name], str):
                del creds
                raise UnreadableCredentials(f"the stored {name} is not text")
    return creds


def build_channel(cfg: StoredChannelConfig, *, allow_unverified: "Collection[str]" = (),
                  guarded_class: "Optional[GuardedClass]" = None, trust_unmarked_address: bool = False,
                  telegram_groups: bool = False, whatsapp_groups: bool = False,
                  chunk_pacing: "Optional[ChunkPacing]" = None, unreadable_as_empty: bool = False,
                  digest: "Optional[Digest]" = None) -> "Optional[Channel]":
    """The adapter of one stored row, or ``None`` for a provider nobody knows or an adapter that did not
    build. Raises :class:`UnreadableCredentials`.

    The credentials are the JSON object ``token``, ``base_url``, ``instance``, ``secret``, and for the Cloud
    API ``verify_token`` and ``graph_version``.

    * ``allow_unverified``: provider names (as the row spells them) that may run with NO secret, for a web
      widget behind the host's own login or for development. Whoever knows the address of such a channel can
      write as any contact. It is about a row with none: one whose secret is only spaces, or only characters no
      screen shows, rejects every delivery.
    * ``guarded_class``: called with the adapter's class for a row that names an address
      (:class:`GuardedClass`). Without it a row that needs the guard is not built.
    * ``trust_unmarked_address=True``: only a row marked with
      :data:`~cogno_gateway.outbound_address.PUBLIC_ONLY_KEY` is held to public addresses. By default every
      row is, except one the host itself marked ``false``: with no mark nobody knows who typed it. A host
      drops the mark from whatever a caller sends.
    * ``telegram_groups``, ``whatsapp_groups``: let group messages through ``parse_inbound``, each only for a
      literal ``True``. On Telegram the bot's handle comes from ``bot_username`` in the credentials; without
      it a mention never calls the bot.
    * ``chunk_pacing``: the pause between the parts of a long private reply.
    * ``unreadable_as_empty=True``: credentials that cannot be read count as none, and the row is built as if
      it had never been filled in."""
    if isinstance(allow_unverified, str):
        raise TypeError("allow_unverified is a collection of provider names")
    provider = (cfg.provider or "").lower()
    who = log_sha(cfg.tenant_id, digest)
    if provider not in KNOWN_PROVIDERS:
        logger.warning("event=channel_unknown_provider provider=%s tenant_sha=%s",
                       log_name(provider), who)
        return None
    creds = _credentials(cfg.credentials, unreadable_as_empty)
    secret_required = provider not in {str(name).lower() for name in allow_unverified}
    secret = creds.get("secret", "")
    if is_blank(secret):
        # Somebody wrote one and there is nothing in it: that row was not left without a secret on purpose.
        secret_required = secret_required or bool(secret)
        secret = ""
    if secret_required and not secret:
        # Said once, here: after this the only sign is a refusal per delivery.
        logger.warning("event=channel_secret_missing provider=%s tenant_sha=%s", provider, who)
    token = creds.get("token", "")
    config = ChannelConfig(token="" if is_blank(token) else token, base_url=creds.get("base_url", ""),
                           instance=creds.get("instance", ""), secret=secret,
                           require_secret=secret_required,
                           extra={k: creds[k] for k in ("verify_token", "graph_version")
                                  if not is_blank(creds.get(k))})
    if chunk_pacing is not None:
        config.chunk_pacing = chunk_pacing
    mark = creds.get(PUBLIC_ONLY_KEY)
    public_only = mark is True if trust_unmarked_address is True else mark is not False
    try:
        if provider == "web":
            return WebChannel(secret=secret, require_secret=secret_required)
        if provider == "telegram":
            if telegram_groups is True:
                config.accept_groups = True
                config.bot_username = str(creds.get("bot_username", "") or "")
                if not config.bot_username:
                    logger.warning("event=group_bot_handle_missing tenant_sha=%s", who)
            return TelegramChannel(config)
        adapter: Any = WhatsAppCloudChannel
        # The Cloud API has an address of its own, so only one that was typed needs the guard.
        guarded = bool(config.base_url)
        if provider in _EVOLUTION:
            adapter, guarded = EvolutionChannel, public_only
            config.accept_groups = whatsapp_groups is True
        if guarded:
            if guarded_class is None:
                raise UnguardedAddress("no guard was given for the address of this channel")
            adapter = guarded_class(adapter, public_only=public_only, tenant_id=cfg.tenant_id)
        return adapter(config)
    except Exception as exc:  # noqa: BLE001 — one bad row does not stop a start-up
        logger.warning("event=channel_build_failed provider=%s tenant_sha=%s error=%s",
                       provider, who, type(exc).__name__)
        return None


def register_row(registry: ChannelRegistry, cfg: StoredChannelConfig, *, build: Build,
                 wrap: "Optional[Wrap]" = None) -> bool:
    """Build one stored row and open its door, or leave it out. Whether it is live.

    The row claims its key first, built or not: a key that two rows hold opens for neither
    (:class:`~cogno_gateway.ingress.registry.ChannelRegistry`). A row that ends with no live channel, whatever
    the reason, is in :meth:`~cogno_gateway.ingress.registry.ChannelRegistry.left_out`.

    ``build`` is :func:`build_channel` with the host's options on it (``functools.partial``). ``wrap`` puts the
    host's own layer around the adapter, one that records every send for example; a row whose layer fails is
    left out, because without it the channel would do what the layer is there to stop."""
    try:
        keyless = is_blank(cfg.webhook_key)
        if keyless:
            registry.leave_out(cfg.tenant_id, cfg.provider)
        else:
            registry.claim(cfg.webhook_key, cfg.tenant_id, cfg.provider)
        channel = build(cfg)
        if channel is None or keyless:
            return False
        if wrap is not None:
            channel = wrap(channel, cfg.tenant_id)
            if channel is None:
                raise TypeError("the layer gave no channel back")
        registry.register(cfg.webhook_key, cfg.tenant_id, channel, provider=cfg.provider)
        return True
    except Exception as exc:  # noqa: BLE001 — one bad row does not stop the others
        logger.warning("event=channel_row_skipped provider=%s tenant_sha=%s error=%s",
                       log_name(cfg.provider), registry.tenant_sha(cfg.tenant_id), type(exc).__name__)
        return False


async def build_registry(store: ChannelConfigStore, *, build: Build, wrap: "Optional[Wrap]" = None,
                         digest: "Optional[Digest]" = None) -> ChannelRegistry:
    """The registry of a process that starts: every enabled row of every tenant (:func:`register_row`)."""
    registry = ChannelRegistry(digest=digest)
    for row in await store.list_all_enabled():
        if row.enabled:
            register_row(registry, row, build=build, wrap=wrap)
    return registry


async def sync_channel(registry: ChannelRegistry, store: ChannelConfigStore, tenant_id: str, provider: str,
                       *, build: Build, wrap: "Optional[Wrap]" = None) -> bool:
    """Make this process agree with the stored rows of ``(tenant_id, family of provider)``. Whether any of
    them is live afterwards.

    The doors close first, before anything is read, so a key that was replaced or disabled stops at once even
    if the store does not answer. The keys stay claimed until the rows have been read: none of them opens for
    another tenant in between. Then every enabled row of the family opens: during a migration a tenant has
    two. Its other channels are not touched, and neither is any row that is not this tenant's.

    Only this process's registry changes. Another worker learns of it when it syncs or starts."""
    family = channel_family(provider)
    registry.close(tenant_id, family)
    async with registry.syncing:
        registry.close(tenant_id, family)
        rows = await store.list_channels(tenant_id)
        registry.withdraw(tenant_id, family)
        for row in rows:
            if row.enabled and row.tenant_id == tenant_id and channel_family(row.provider) == family:
                register_row(registry, row, build=build, wrap=wrap)
        return any(channel_family(live.provider) == family for live in registry.all_for_tenant(tenant_id))


class ChannelChangeRef:
    """A :func:`sync_channel` that can be handed out before the registry exists.

    Routes that save a channel are often built before the registry is. Give them this, and set ``inner`` to
    ``async (tenant_id, provider) -> bool`` later. Until then it answers ``False``: the row is saved and
    nothing is live."""

    inner: "Optional[Callable[[str, str], Awaitable[bool]]]" = None

    async def __call__(self, tenant_id: str, provider: str) -> bool:
        if self.inner is None:
            return False
        return bool(await self.inner(tenant_id, provider))
