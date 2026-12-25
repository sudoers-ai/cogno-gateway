"""
cogno_gateway.ingress.stored — the stored row a live channel is built from.

:class:`StoredChannelConfig` is what a host keeps of one channel of one tenant, and
:class:`ChannelConfigStore` where it keeps it. It is not
:class:`cogno_gateway.types.ChannelConfig`, which is what an adapter is handed;
:mod:`cogno_gateway.ingress.factory` goes from one to the other.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional, Protocol, runtime_checkable

from cogno_gateway.ingress.webhook_keys import WebhookKeyCollision, is_blank, same_webhook_key

__all__ = ["ChannelConfigStore", "InMemoryChannelConfigStore", "StoredChannelConfig"]


@dataclass(frozen=True)
class StoredChannelConfig:
    """One channel of one tenant. ``credentials`` is the JSON text of what the adapter needs, which a host
    encrypts at rest; it and ``webhook_key`` stay out of the ``repr``."""

    tenant_id: str
    provider: str
    credentials: str = field(default="", repr=False)
    webhook_key: str = field(default="", repr=False)
    enabled: bool = True


@runtime_checkable
class ChannelConfigStore(Protocol):
    """The channels of every tenant, one per ``(tenant_id, provider)``. A ``webhook_key`` belongs to one row
    across ALL tenants: it is what routes a delivery, so an adapter over a database makes it unique there."""

    async def list_channels(self, tenant_id: str) -> "list[StoredChannelConfig]":
        """This tenant's rows, disabled ones included."""
        ...

    async def upsert(self, config: StoredChannelConfig) -> None:
        """Write one row, in place of the one with the same tenant and provider."""
        ...

    async def delete(self, tenant_id: str, provider: str) -> bool:
        """Remove one row. Whether there was one."""
        ...

    async def get_by_webhook_key(self, webhook_key: str) -> "Optional[StoredChannelConfig]":
        """The row a key routes to, or ``None``. A blank key routes nowhere."""
        ...

    async def list_all_enabled(self) -> "list[StoredChannelConfig]":
        """Every tenant's enabled rows: what a process registers when it starts."""
        ...


class InMemoryChannelConfigStore:
    """Rows of this process only, for development and tests.

    Writing a key that is another row's raises :class:`WebhookKeyCollision`, as a unique index would.
    ``allow_shared_keys=True`` keeps both, and the key then routes to whichever was written first."""

    def __init__(self, *, allow_shared_keys: bool = False) -> None:
        self._rows: "dict[tuple[str, str], StoredChannelConfig]" = {}
        self._allow_shared_keys = allow_shared_keys is True

    def _holding(self, webhook_key: str) -> "list[StoredChannelConfig]":
        """Every row is compared, so the time does not say how far down a match was."""
        return [row for row in self._rows.values() if same_webhook_key(row.webhook_key, webhook_key)]

    async def list_channels(self, tenant_id: str) -> "list[StoredChannelConfig]":
        return [row for (tenant, _), row in self._rows.items() if tenant == tenant_id]

    async def upsert(self, config: StoredChannelConfig) -> None:
        place = (config.tenant_id, config.provider)
        if not self._allow_shared_keys and any(
                (row.tenant_id, row.provider) != place for row in self._holding(config.webhook_key)):
            raise WebhookKeyCollision("this webhook key belongs to another channel")
        self._rows[place] = config

    async def delete(self, tenant_id: str, provider: str) -> bool:
        return self._rows.pop((tenant_id, provider), None) is not None

    async def get_by_webhook_key(self, webhook_key: str) -> "Optional[StoredChannelConfig]":
        if is_blank(webhook_key):
            return None
        return next(iter(self._holding(webhook_key)), None)

    async def list_all_enabled(self) -> "list[StoredChannelConfig]":
        return [row for row in self._rows.values() if row.enabled]
