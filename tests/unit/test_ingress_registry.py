"""One key, one company: what a delivery's key opens, and what it never does."""

import hmac
import itertools
import logging
from types import SimpleNamespace as Adapter

import pytest

from cogno_gateway.ingress.registry import ChannelRegistry, RegisteredChannel
from cogno_gateway.ingress.webhook_keys import WebhookKeyCollision

LOG = "cogno_gateway.ingress.registry"


def opened(**doors):
    """A registry with ``tenant_provider="family"`` doors, each under the key ``door-<tenant_provider>``."""
    registry = ChannelRegistry(digest=lambda tenant: f"sha-of-{len(tenant)}")
    for name, family in doors.items():
        tenant, provider = name.split("__")
        registry.register(f"door-{name}", tenant, Adapter(name=family), provider)
    return registry


def test_a_key_opens_its_own_channel_and_nothing_else():
    registry = opened(fern__telegram="telegram", moss__telegram="telegram")
    assert registry.get("door-fern__telegram").tenant_id == "fern"
    assert registry.get("door-moss__telegram").tenant_id == "moss"
    for wrong in ("", " ", None, "door-", "DOOR-fern__telegram", "door-fern__telegram ", 7, b"door"):
        assert registry.get(wrong) is None


def test_a_key_is_compared_in_constant_time(monkeypatch):
    registry = opened(fern__telegram="telegram")
    compared = []
    monkeypatch.setattr(hmac, "compare_digest", lambda a, b: compared.append((a, b)) or False)
    assert registry.get("door-fern__telegram") is None        # the comparison has the last word
    assert len(compared) == 1


def test_an_entry_whose_key_was_changed_by_hand_opens_nothing():
    registry = opened(fern__telegram="telegram")
    registry.get("door-fern__telegram").key = ""
    assert registry.get("door-fern__telegram") is None


@pytest.mark.parametrize("blank", ["", " ", None, 0])
def test_a_door_needs_a_key_and_a_tenant(blank):
    registry = ChannelRegistry()
    with pytest.raises(ValueError):
        registry.register(blank, "fern", Adapter(name="web"))
    with pytest.raises(ValueError):
        registry.register("door", blank, Adapter(name="web"))
    assert registry.keys() == [] and registry.unregister(blank) is False


def claimed(registry, *channels, key="door"):
    """Register each ``(tenant, provider)`` under one key, and return how many were refused."""
    refused = 0
    for tenant, provider in channels:
        try:
            registry.register(key, tenant, Adapter(name=provider), provider)
        except WebhookKeyCollision as said:
            assert key not in str(said) and tenant not in str(said)
            refused += 1
    return refused


ONE_KEY = [("fern", "web"), ("moss", "web"), ("moss", "telegram")]


@pytest.mark.parametrize("order", [o for n in (2, 3) for o in itertools.permutations(ONE_KEY, n)], ids=str)
def test_a_key_claimed_twice_opens_for_nobody_whatever_the_order(order):
    registry = ChannelRegistry()
    assert claimed(registry, *order) == len(order) - 1
    assert registry.get("door") is None and registry.keys() == []
    for tenant in ("fern", "moss"):
        assert registry.all_for_tenant(tenant) == [] and registry.for_tenant(tenant) is None
        assert registry.for_provider(tenant, "web") is None
    assert claimed(registry, *order) == len(order)                     # asking again changes nothing
    assert registry.get("door") is None
    assert registry.unregister("door") is False                        # there is no door to close
    assert claimed(registry, order[0]) == 1 and registry.get("door") is None


@pytest.mark.parametrize("order", [ONE_KEY[:2], ONE_KEY[1::-1]], ids=["fern first", "moss first"])
@pytest.mark.parametrize("leaves,stays", [("fern", "moss"), ("moss", "fern")])
def test_the_claim_that_is_left_opens_again(order, leaves, stays):
    registry = ChannelRegistry()
    claimed(registry, *order)
    registry.withdraw(leaves, "telegram")                              # another family: nothing of this key
    registry.withdraw("reed", "web")
    assert registry.get("door") is None
    registry.withdraw(leaves, "web")
    assert registry.get("door").tenant_id == stays and registry.keys() == ["door"]
    registry.withdraw(stays, "web")
    assert registry.get("door") is None and registry._claims == {}     # nothing is kept of a key nobody claims
    assert claimed(registry, (leaves, "web")) == 0


def test_a_closed_door_keeps_its_claim():
    registry = opened(fern__whatsapp_evo="whatsapp", fern__web="web", moss__web="web")
    registry.close("fern", "whatsapp")
    assert registry.keys() == ["door-fern__web", "door-moss__web"]
    assert claimed(registry, ("moss", "telegram"), key="door-fern__whatsapp_evo") == 1
    assert registry.get("door-fern__whatsapp_evo") is None
    registry.withdraw("fern", "whatsapp")
    assert registry.get("door-fern__whatsapp_evo").tenant_id == "moss"


def test_a_claim_with_nothing_behind_it_opens_nothing():
    registry = ChannelRegistry()
    assert registry.claim("door", "fern", "WEB") is registry.claim("door", "fern", "web") is True
    assert registry.get("door") is None and registry.keys() == [] and registry.unregister("door") is False
    assert registry.claim("door", "moss") is False
    assert claimed(registry, ("moss", "")) == 1 and registry.get("door") is None
    for blank in ("", " ", None):
        with pytest.raises(ValueError):
            registry.claim(blank, "fern")
        with pytest.raises(ValueError):
            registry.claim("door", blank)


def test_a_key_claimed_twice_is_said_once_and_without_the_key(caplog):
    registry = ChannelRegistry(digest=lambda text: f"sha-of-{len(text)}")
    with caplog.at_level(logging.WARNING, LOG):
        claimed(registry, ("fern", "web"))
        assert caplog.records == []
        claimed(registry, ("willow", "web"), ("fern", "web"), ("willow", "web"))
    assert [r.getMessage() for r in caplog.records] == [
        "event=webhook_key_claimed_twice key_sha=sha-of-4 claims=2 tenant_sha=sha-of-4,sha-of-6 "
        "error=WebhookKeyCollision"]


def test_the_same_channel_replaces_itself():
    registry = opened(fern__web="web")
    new = Adapter(name="web")
    entry = registry.register("door-fern__web", "fern", new, "Web")
    assert registry.get("door-fern__web") is entry and entry.channel is new and entry.provider == "web"
    assert registry.keys() == ["door-fern__web"]


def test_two_spellings_of_a_provider_are_one_channel_and_the_last_one_answers(caplog):
    registry, last = ChannelRegistry(), Adapter(name="whatsapp")
    with caplog.at_level(logging.WARNING):
        registry.register("door", "fern", Adapter(name="whatsapp"), "whatsapp_evo")
        entry = registry.register("door", "fern", last, "WhatsApp_Evo")
    assert registry.get("door") is entry and entry.channel is last and entry.provider == "whatsapp_evo"
    assert registry.all_for_tenant("fern") == [entry] and caplog.records == []


def test_a_closed_door_stays_closed():
    registry = opened(fern__web="web", fern__telegram="telegram")
    assert registry.unregister("door-fern__web") is True
    assert registry.unregister("door-fern__web") is False
    assert registry.get("door-fern__web") is None
    assert registry.keys() == ["door-fern__telegram"]


def test_the_channels_of_a_tenant():
    registry = opened(fern__web="web", moss__web="web", fern__telegram="telegram")
    assert [r.provider for r in registry.all_for_tenant("fern")] == ["web", "telegram"]
    assert registry.for_tenant("fern").provider == "web"
    for nobody in ("", None, "reed"):
        assert registry.for_tenant(nobody) is None and registry.all_for_tenant(nobody) == []
        assert registry.for_provider(nobody, "web") is None


def test_with_one_channel_the_stamp_does_not_matter():
    registry = opened(fern__web="web", moss__telegram="telegram")
    for stamp in ("SIGNAL", "", None, "telegram"):
        assert registry.for_provider("fern", stamp).provider == "web"


def test_with_several_the_stamp_decides_and_nobody_guesses():
    registry = opened(fern__telegram="telegram", fern__whatsapp_evo="whatsapp")
    assert registry.for_provider("fern", "WHATSAPP").provider == "whatsapp_evo"
    assert registry.for_provider("fern", "meta").provider == "whatsapp_evo"
    assert registry.for_provider("fern", "Telegram").provider == "telegram"
    for nowhere in ("signal", "", None):
        assert registry.for_provider("fern", nowhere) is None


def test_an_adapter_with_no_name_is_nobodys_channel():
    registry = opened(fern__telegram="telegram", fern__web="")
    assert registry.for_provider("fern", "") is None and registry.for_provider("fern", None) is None
    assert registry.register("door", "fern", object(), None).provider == ""


def test_two_whatsapp_channels_give_the_official_one_and_say_so(caplog):
    registry = opened(fern__whatsapp_evo="whatsapp", fern__whatsapp_cloud="whatsapp", fern__web="web")
    with caplog.at_level(logging.WARNING, LOG):
        assert registry.for_provider("fern", "web").provider == "web"
        assert caplog.records == []                          # one candidate is no choice
        assert registry.for_provider("fern", "whatsapp").provider == "whatsapp_cloud"
    assert [r.getMessage() for r in caplog.records] == [
        "event=channel_provider_ambiguous tenant_sha=sha-of-4 family=whatsapp candidates=2"]
    neither = opened(fern__whatsapp_evo="whatsapp", fern__evolution="whatsapp")
    assert neither.for_provider("fern", "whatsapp").provider == "whatsapp_evo"


def test_no_line_and_no_repr_has_a_key_or_a_tenant(caplog):
    registry = ChannelRegistry()                             # no digest, and no provider on the entries
    registry.register("door-secret-1", "fern", Adapter(name="whatsapp"))
    registry.register("door-secret-2", "fern", Adapter(name="whatsapp"))
    with caplog.at_level(logging.DEBUG, LOG):
        assert registry.for_provider("fern", "whatsapp").key == "door-secret-1"
    assert "tenant_sha=- " in caplog.text
    assert "secret" not in caplog.text and "fern" not in caplog.text
    shown = repr(RegisteredChannel(key="door-secret-1", tenant_id="fern", channel=Adapter(token="secret")))
    assert "secret" not in shown and "fern" in shown
