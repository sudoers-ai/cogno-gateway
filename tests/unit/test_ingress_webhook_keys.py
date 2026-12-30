"""The key in the webhook's path: random, one owner, compared in constant time, and never shown."""

import hmac
import re
import secrets
from types import SimpleNamespace as Row

import pytest

from cogno_gateway.ingress import webhook_keys as wk
from cogno_gateway.ingress.stored import (
    ChannelConfigStore,
    InMemoryChannelConfigStore,
    StoredChannelConfig,
)
from cogno_gateway.ingress.webhook_keys import (
    WebhookKeyCollision,
    derived_webhook_key,
    mint_webhook_key,
    same_webhook_key,
    unique_webhook_key,
    webhook_key_for_save,
)


def row(tenant="fern", provider="telegram", key="", **more):
    return StoredChannelConfig(tenant_id=tenant, provider=provider, webhook_key=key, **more)


# ── comparing ──
@pytest.mark.parametrize("configured", ["", "  ", None, 0, b"k", "\n"])
def test_a_key_nobody_configured_matches_nothing(configured):
    assert not same_webhook_key(configured, configured)
    assert not same_webhook_key(configured, "k")
    assert not same_webhook_key("k", configured)


def test_only_the_same_key_matches():
    assert same_webhook_key("door-1", "door-1") and same_webhook_key("dé\ud800", "dé\ud800")
    for other in ("door-2", "door-", "door-11", "DOOR-1", " door-1", "door-1 "):
        assert not same_webhook_key("door-1", other)


def test_a_comparison_goes_through_a_constant_time_one(monkeypatch):
    seen = []
    monkeypatch.setattr(hmac, "compare_digest", lambda a, b: seen.append((a, b)) or False)
    assert not same_webhook_key("door-1", "door-1")
    ((a, b),) = seen
    assert a == b and len(a) == 32                    # digests: not even the length of a key is told
    same_webhook_key("a", "a much longer key")
    assert {len(side) for side in seen[1]} == {32}


# ── minting ──
def test_a_minted_key_is_random_and_safe_in_a_path(monkeypatch):
    keys = {mint_webhook_key() for _ in range(200)}
    assert len(keys) == 200 and all(re.fullmatch(r"[A-Za-z0-9_-]{32}", k) for k in keys)
    asked = []
    monkeypatch.setattr(secrets, "token_urlsafe", lambda n: asked.append(n) or "minted")
    assert mint_webhook_key() == "minted" and asked == [24]


async def test_a_key_somebody_holds_is_never_handed_out():
    store = InMemoryChannelConfigStore()
    await store.upsert(row(key="taken"))
    minted = iter(["taken", "", " ", "free"])
    assert await unique_webhook_key(store, mint=lambda: next(minted)) == "free"
    with pytest.raises(WebhookKeyCollision, match="after 5 attempts") as said:
        await unique_webhook_key(store, mint=lambda: "taken")
    assert "taken" not in str(said.value)
    for none in (0, -3):
        with pytest.raises(WebhookKeyCollision):
            await unique_webhook_key(store, attempts=none, mint=lambda: "free")


async def test_a_store_that_does_not_answer_is_not_a_free_key():
    class Down:
        async def get_by_webhook_key(self, webhook_key):
            raise ConnectionError

    with pytest.raises(ConnectionError):
        await unique_webhook_key(Down())


# ── the key a save writes ──
async def test_a_new_channel_gets_a_random_key_whatever_its_provider():
    store = InMemoryChannelConfigStore()
    for provider in ("telegram", "whatsapp_evo", "whatsapp_cloud", "web"):
        for existing in (None, row(provider=provider), row(provider=provider, key=" ")):
            key = await webhook_key_for_save(store, "fern", provider, existing)
            assert re.fullmatch(r"[A-Za-z0-9_-]{32}", key)


async def test_a_save_never_moves_the_door():
    store = InMemoryChannelConfigStore()
    for held in ("telegram-fern", "any-other"):
        assert await webhook_key_for_save(store, "fern", "telegram", row(key=held)) == held


async def test_the_key_of_another_tenant_is_never_taken():
    store = InMemoryChannelConfigStore()
    key = await webhook_key_for_save(store, "fern", "telegram", row(tenant="moss", key="moss-door"),
                                     mint=lambda: "fresh")
    assert key == "fresh"


async def test_the_guessable_key_is_only_written_when_asked_for():
    store = InMemoryChannelConfigStore()

    async def saved(provider, asked, existing=None):
        return await webhook_key_for_save(store, "fern", provider, existing, derived_key_for=asked,
                                          mint=lambda: "fresh")

    assert await saved("whatsapp_evo", lambda p: p != "telegram") == "whatsapp_evo-fern"
    assert await saved("whatsapp_evo", lambda p: True, row(key="held")) == "whatsapp_evo-fern"
    assert await saved("telegram", lambda p: p != "telegram") == "fresh"
    for almost in (1, "true", "false", None):
        assert await saved("whatsapp_evo", lambda p: almost) == "fresh"


def test_the_guessable_key():
    assert derived_webhook_key("telegram", "fern") == "telegram-fern"
    for args in (("", "fern"), ("telegram", ""), ("telegram", " "), ("telegram", None)):
        with pytest.raises(ValueError):
            derived_webhook_key(*args)


async def test_a_channel_needs_a_tenant():
    for blank in ("", " ", None):
        with pytest.raises(ValueError):
            await webhook_key_for_save(InMemoryChannelConfigStore(), blank, "telegram", None)


# ── the stored rows ──
async def test_rows_are_written_in_place_and_kept_by_tenant():
    store = InMemoryChannelConfigStore()
    assert isinstance(store, ChannelConfigStore)
    await store.upsert(row(key="a", credentials="{}"))
    await store.upsert(row(tenant="moss", key="b", enabled=False))
    await store.upsert(row(key="a", credentials='{"token": "t"}'))
    assert [r.credentials for r in await store.list_channels("fern")] == ['{"token": "t"}']
    assert await store.list_channels("") == []
    assert [r.tenant_id for r in await store.list_all_enabled()] == ["fern"]
    assert await store.delete("fern", "telegram") is True
    assert await store.delete("fern", "telegram") is False
    assert [r.tenant_id for r in await store.list_channels("moss")] == ["moss"]


async def test_a_key_routes_to_its_row_and_a_blank_one_nowhere():
    store = InMemoryChannelConfigStore()
    await store.upsert(row(key="a"))
    await store.upsert(row(tenant="moss", key=""))
    await store.upsert(row(tenant="reed", key=""))              # two rows with no key are not a collision
    assert (await store.get_by_webhook_key("a")).tenant_id == "fern"
    for nothing in ("", " ", None, "b"):
        assert await store.get_by_webhook_key(nothing) is None


async def test_two_channels_cannot_hold_one_key():
    store = InMemoryChannelConfigStore()
    await store.upsert(row(key="shared"))
    for other in (row(tenant="moss", key="shared"), row(provider="web", key="shared")):
        with pytest.raises(WebhookKeyCollision) as said:
            await store.upsert(other)
        assert "shared" not in str(said.value)
    assert (await store.get_by_webhook_key("shared")).tenant_id == "fern"
    assert await store.list_channels("moss") == []


async def test_no_option_lets_a_store_hold_a_key_twice():
    with pytest.raises(TypeError):
        InMemoryChannelConfigStore(allow_shared_keys=True)
    store = InMemoryChannelConfigStore()
    await store.upsert(row(key="shared"))
    await store.upsert(row(key="moved"))                        # the key is free once its row has another
    await store.upsert(row(tenant="moss", key="shared"))
    assert (await store.get_by_webhook_key("shared")).tenant_id == "moss"


async def test_every_row_is_compared_whatever_the_first_says(monkeypatch):
    store = InMemoryChannelConfigStore()
    for tenant in ("fern", "moss", "reed"):
        await store.upsert(row(tenant=tenant, key=f"door-{tenant}"))
    compared = []
    real = hmac.compare_digest
    monkeypatch.setattr(hmac, "compare_digest", lambda a, b: compared.append(1) or real(a, b))
    assert (await store.get_by_webhook_key("door-fern")).tenant_id == "fern"
    assert len(compared) == 3


def test_a_row_never_shows_its_key_or_its_credentials():
    shown = repr(row(key="door-secret", credentials='{"token": "bot-secret"}'))
    assert "secret" not in shown and "fern" in shown
    assert row() == StoredChannelConfig("fern", "telegram", "", "", True)


def test_blank_is_anything_that_is_no_text():
    assert all(wk.is_blank(v) for v in (None, "", " \t", 0, b"x", Row())) and not wk.is_blank("x")
    assert all(wk.is_blank(v) for v in ("\u200b", "\x00", "\u2060 \n", "\ufeff")) and not wk.is_blank("\u200b7")
