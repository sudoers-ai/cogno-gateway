"""A sender is a known contact only by its own id, on its own channel, in its own tenant."""

from types import SimpleNamespace as Contact

import pytest

from cogno_gateway.ingress.directory import (
    ChannelIdentityStore,
    DirectoryChannelIdentityStore,
    InMemoryChannelIdentityStore,
)

NUMBER = "447700900123"
JID = NUMBER + "@s.whatsapp" + ".net"


class Directory:
    def __init__(self, **tenants):
        self.tenants, self.asked = tenants, []

    async def list_identities(self, tenant_id):
        self.asked.append(tenant_id)
        return self.tenants.get(tenant_id, [])


ROSE = Contact(user_id="+44 7700 900123", extra={"provider": "WHATSAPP"})
IVY = Contact(user_id="7700", extra={"provider": "telegram", "is_enabled": False})
MOSS = Contact(user_id="visit-1", extra={})
FERN = Contact(user_id="visit-2", extra=None)


@pytest.fixture
def directory():
    return Directory(garden=[ROSE, IVY, MOSS, FERN], quarry=[Contact(user_id="1", extra={"provider": "web"})])


async def test_a_number_is_found_however_it_is_written(directory):
    store = DirectoryChannelIdentityStore(directory)
    assert isinstance(store, ChannelIdentityStore)
    assert await store.get("garden", "WhatsApp", JID) is ROSE
    assert await store.get("garden", "whatsapp", NUMBER) is ROSE
    assert await store.get("garden", "whatsapp", JID.replace("@", ":4@")) is ROSE


async def test_a_stored_id_nobody_can_read_does_not_hide_the_others(directory):
    unclear = Contact(user_id=f"{NUMBER}/{NUMBER}", extra={"provider": "whatsapp"})
    store = DirectoryChannelIdentityStore(Directory(garden=[unclear, ROSE]))
    assert await store.get("garden", "whatsapp", NUMBER) is ROSE
    assert await store.get("garden", "whatsapp", unclear.user_id) is unclear           # to the letter


@pytest.mark.parametrize("relaxed", [False, True])
async def test_somebody_nobody_knows_is_not_a_contact(directory, relaxed):
    store = DirectoryChannelIdentityStore(directory, match_unstamped=relaxed)
    for sender in ("447700900124", "900123", "77@lid", "+", "somebody", f"crm-{NUMBER}", f"{NUMBER}@lid",
                   f"US.{NUMBER}", f"{NUMBER}:4", "44770090012:3" + JID[len(NUMBER):]):
        assert await store.get("garden", "whatsapp", sender) is None
    for sender in ("+7700", "77 00", " 7700", "770"):          # only WhatsApp writes one id several ways
        assert await store.get("garden", "telegram", sender) is None


async def test_the_contacts_of_another_tenant_are_never_found(directory):
    store = DirectoryChannelIdentityStore(directory, match_unstamped=True)
    assert await store.get("quarry", "whatsapp", JID) is None
    assert directory.asked == ["quarry"]


async def test_the_same_id_on_another_channel_is_somebody_else(directory):
    """A browser chooses its own session id: a phone number there is not that phone's owner."""
    for relaxed in (False, True):
        store = DirectoryChannelIdentityStore(directory, match_unstamped=relaxed)
        assert await store.get("garden", "web", "+44 7700 900123") is None
        assert await store.get("garden", "telegram", JID) is None
        assert await store.get("garden", "telegram", "7700") is IVY


async def test_a_contact_with_no_channel_recorded_is_matched_only_on_request(directory):
    strict = DirectoryChannelIdentityStore(directory)
    relaxed = DirectoryChannelIdentityStore(directory, match_unstamped=True)
    for contact in (MOSS, FERN):
        assert await strict.get("garden", "web", contact.user_id) is None
        assert await relaxed.get("garden", "web", contact.user_id) is contact
    for no_channel in ("", None):
        assert await strict.get("garden", no_channel, "7700") is None
        assert await strict.get("garden", no_channel, "visit-1") is None
        assert await relaxed.get("garden", no_channel, "7700") is IVY


@pytest.mark.parametrize("almost", [1, "true", "false", None])
async def test_only_a_literal_true_relaxes_it(directory, almost):
    store = DirectoryChannelIdentityStore(directory, match_unstamped=almost)
    assert await store.get("garden", "web", "visit-1") is None


async def test_no_sender_is_nobody(directory):
    store = DirectoryChannelIdentityStore(directory, match_unstamped=True)
    assert await store.get("garden", "web", "") is None
    assert directory.asked == []


async def test_a_directory_that_fails_is_not_an_unknown_contact():
    class Down:
        async def list_identities(self, tenant_id):
            raise ConnectionError

    with pytest.raises(ConnectionError):
        await DirectoryChannelIdentityStore(Down()).get("garden", "web", "7")


async def test_the_in_memory_store_keeps_tenants_and_channels_apart():
    store = InMemoryChannelIdentityStore()
    store.add("garden", "web", "7", ROSE)
    assert isinstance(store, ChannelIdentityStore)
    assert await store.get("garden", "web", "7") is ROSE
    assert await store.get("quarry", "web", "7") is await store.get("garden", "telegram", "7") is None
