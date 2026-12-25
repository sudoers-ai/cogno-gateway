"""One key, one company: what a delivery's key opens, and what it never does."""

import hmac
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


def test_a_key_is_never_taken_from_another_tenant():
    registry = ChannelRegistry()
    registry.register("door", "fern", Adapter(name="web"), "WEB")
    for almost in (False, None, 1, "true"):
        with pytest.raises(WebhookKeyCollision) as said:
            registry.register("door", "moss", Adapter(name="web"), allow_key_takeover=almost)
        assert "door" not in str(said.value) and "fern" not in str(said.value)
    assert registry.get("door").tenant_id == "fern" and registry.get("door").provider == "web"
    registry.register("door", "moss", Adapter(name="web"), allow_key_takeover=True)
    assert registry.get("door").tenant_id == "moss" and registry.all_for_tenant("fern") == []


def test_the_same_tenant_replaces_its_own_channel():
    registry = opened(fern__web="web")
    new = Adapter(name="telegram")
    entry = registry.register("door-fern__web", "fern", new, "Telegram")
    assert registry.get("door-fern__web") is entry and entry.channel is new and entry.provider == "telegram"
    assert registry.keys() == ["door-fern__web"]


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
