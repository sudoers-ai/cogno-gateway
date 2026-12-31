"""
cogno_gateway.ingress.webhook_keys — the key in the webhook's path.

``/webhook/<key>`` says which company a delivery is for, before anything of it is believed. The secret that
``verify`` checks is another thing: the key is the door and the secret is its lock. A key that can be guessed
gives away where the door is, so keys are minted at random.

A key is compared in constant time (:func:`same_webhook_key`), and never written to a log, an exception or a
``repr``.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from typing import Any, Callable, Optional, Protocol

__all__ = [
    "WebhookKeyCollision",
    "derived_webhook_key",
    "mint_webhook_key",
    "same_webhook_key",
    "unique_webhook_key",
    "webhook_key_for_save",
]


class WebhookKeyCollision(RuntimeError):
    """A key that is already somebody's: storing or registering it would hand over their deliveries."""


class KeyLookup(Protocol):
    """The part of a channel store that says whose a key is."""

    async def get_by_webhook_key(self, webhook_key: str) -> Any:
        """The row that holds this key, or ``None``."""
        ...


def is_blank(value: Any) -> bool:
    """Whether ``value`` is no usable text: absent, empty, not text at all, or only characters that no screen
    shows (spaces, line breaks, the zero-width ones). A key, a secret or a token made of those is none."""
    return not isinstance(value, str) or not any(c.isprintable() and not c.isspace() for c in value)


def key_digest(key: str) -> bytes:
    """What a key is looked up and compared by, so that the time either takes says nothing of its text."""
    return hashlib.sha256(key.encode("utf-8", "surrogatepass")).digest()


def same_webhook_key(configured: Any, presented: Any) -> bool:
    """Whether a delivery presents the configured key, in constant time. A blank one, on either side, is
    never a match: a channel with no key has no door."""
    if is_blank(configured) or is_blank(presented):
        return False
    return hmac.compare_digest(key_digest(configured), key_digest(presented))


def mint_webhook_key() -> str:
    """A fresh key: 24 random bytes as 32 characters of ``A-Za-z0-9-_``, safe in a URL's path."""
    return secrets.token_urlsafe(24)


def derived_webhook_key(provider: str, tenant_id: str) -> str:
    """The GUESSABLE key ``<provider>-<tenant_id>``: whoever knows the tenant's id knows the door.

    Here to recognize the ones already registered at a provider. To write one, a caller has to ask for it
    (``derived_key_for`` of :func:`webhook_key_for_save`). A blank part raises ``ValueError``."""
    if is_blank(provider) or is_blank(tenant_id):
        raise ValueError("a derived key needs a provider and a tenant")
    return f"{provider}-{tenant_id}"


async def unique_webhook_key(store: KeyLookup, *, attempts: int = 5,
                             mint: Callable[[], str] = mint_webhook_key) -> str:
    """A minted key that no stored channel holds. Raises :class:`WebhookKeyCollision` when every attempt was
    taken; what ``store`` raises goes through, because an unanswered question is not a free key."""
    for _ in range(attempts):
        key = mint()
        if not is_blank(key) and await store.get_by_webhook_key(key) is None:
            return key
    raise WebhookKeyCollision("no free webhook key after %d attempts" % attempts)


async def webhook_key_for_save(store: KeyLookup, tenant_id: str, provider: str, existing: Any, *,
                               derived_key_for: "Optional[Callable[[str], bool]]" = None,
                               mint: Callable[[], str] = mint_webhook_key) -> str:
    """The key to write when a channel is saved.

    A channel that has one keeps it, because the provider delivers there: moving the door is a separate act,
    done together with registering the new address. Otherwise a fresh random one. ``existing`` is the stored
    row, or ``None``; a row of ANOTHER tenant is not this channel's, and its key is not taken.

    ``derived_key_for(provider)`` returning ``True`` writes the guessable :func:`derived_webhook_key`, whatever
    the row had. It is for a provider whose registered address is composed from the tenant's id somewhere
    else, where a random key would leave the provider delivering to a door that is not there. The channel's
    secret is then all that protects it."""
    if is_blank(tenant_id):
        raise ValueError("a channel needs a tenant")
    if derived_key_for is not None and derived_key_for(provider) is True:
        return derived_webhook_key(provider, tenant_id)
    if (existing is not None and existing.tenant_id == tenant_id
            and not is_blank(existing.webhook_key)):
        return existing.webhook_key
    return await unique_webhook_key(store, mint=mint)
