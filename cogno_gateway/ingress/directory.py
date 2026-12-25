"""
cogno_gateway.ingress.directory — who, among the known contacts, a sender is.

**A channel proves a delivery, not a person.** ``verify`` says that the provider sent it, or that the caller
holds the secret. The sender is a field of the body: the provider's word on Telegram and WhatsApp, the
browser's choice on a web widget. Whatever a contact found here may do, it may do on that word alone.

So a contact is matched on the id AND on the channel recorded for it. One with no channel recorded could be
claimed from any of them, by a browser that sends its phone number as a session id, and is not matched
unless a host asks for it.
"""

from __future__ import annotations

from typing import Any, Iterable, Optional, Protocol, runtime_checkable

from cogno_gateway.ingress.ids import same_whatsapp_id

__all__ = [
    "ChannelIdentityStore",
    "ContactDirectory",
    "DirectoryChannelIdentityStore",
    "InMemoryChannelIdentityStore",
]


@runtime_checkable
class ChannelIdentityStore(Protocol):
    """The contact behind a sender, or ``None`` when nobody knows them. What an identity is belongs to the
    host; here it is passed along."""

    async def get(self, tenant_id: str, channel: str, sender: str) -> "Optional[Any]":
        """The contact of THIS tenant with this id on this channel."""
        ...


class ContactDirectory(Protocol):
    """The contacts of a tenant. Each has ``user_id`` (its id on the channel) and ``extra``, a mapping whose
    ``"provider"`` is the channel."""

    async def list_identities(self, tenant_id: str) -> "Iterable[Any]":
        """Every contact of this tenant."""
        ...


class InMemoryChannelIdentityStore:
    """Contacts of this process only, for development and tests."""

    def __init__(self) -> None:
        self._contacts: "dict[tuple[str, str, str], Any]" = {}

    def add(self, tenant_id: str, channel: str, sender: str, identity: Any) -> None:
        """Know ``sender`` on ``channel`` as ``identity``."""
        self._contacts[(tenant_id, channel, sender)] = identity

    async def get(self, tenant_id: str, channel: str, sender: str) -> "Optional[Any]":
        return self._contacts.get((tenant_id, channel, sender))


class DirectoryChannelIdentityStore:
    """:class:`ChannelIdentityStore` over a :class:`ContactDirectory`.

    The id must be the same, to the letter; on WhatsApp, the same number however it is written. The channel
    must be the one recorded on the contact. ``match_unstamped=True`` also matches on the id alone, when the
    contact has no channel recorded or the caller names none: anybody who can choose the sender on ANY
    channel is then that contact.

    A contact somebody disabled is returned too. ``None`` would read as "unknown", which a host may answer by
    registering a new guest; the difference between the two is the caller's to act on.

    It reads the whole directory on every lookup, which suits a tenant of a few thousand contacts."""

    def __init__(self, directory: ContactDirectory, *, match_unstamped: bool = False) -> None:
        self._directory = directory
        self._match_unstamped = match_unstamped is True

    async def get(self, tenant_id: str, channel: str, sender: str) -> "Optional[Any]":
        if not sender:
            return None
        wanted = (channel or "").lower()
        for contact in await self._directory.list_identities(tenant_id):
            if contact.user_id != sender and not (
                    wanted == "whatsapp" and same_whatsapp_id(contact.user_id, sender)):
                continue
            recorded = str((contact.extra or {}).get("provider", "")).lower()
            if (wanted and recorded == wanted) or (
                    self._match_unstamped and not (recorded and wanted)):
                return contact
        return None
