"""The outbound typing indicator (``send_typing``) on every channel.

Telegram and WhatsApp/Evolution each make ONE provider call and report ``True``; the web widget
and the WhatsApp Cloud API make no call and report ``False`` (the signal a keepalive reads to stop
looping). A transport failure is swallowed and reported as ``False`` — a typing indicator must
never raise into the turn running behind it.
"""

import httpx
import pytest

from cogno_gateway import (
    ChannelConfig,
    EvolutionChannel,
    TelegramChannel,
    WebChannel,
    WhatsAppCloudChannel,
)
from tests.conftest import body_of

TG = ChannelConfig(token="BOT123", secret="sek")
EVO = ChannelConfig(base_url="http://evo:8080/", token="APIKEY", instance="inst1")
CLOUD = ChannelConfig(token="CloudTok", instance="PHONE_ID", secret="appsecret")


# ── Telegram ──────────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_telegram_typing_posts_chat_action(fake_httpx):
    ok = await TelegramChannel(TG).send_typing("42")
    assert ok is True
    calls = [c for c in fake_httpx.calls if "sendChatAction" in c["url"]]
    assert len(calls) == 1                       # ONE provider call per keepalive tick
    assert body_of(calls[0]) == {"chat_id": "42", "action": "typing"}


@pytest.mark.asyncio
async def test_telegram_typing_recording_variant(fake_httpx):
    await TelegramChannel(TG).send_typing("42", recording=True)
    calls = [c for c in fake_httpx.calls if "sendChatAction" in c["url"]]
    assert body_of(calls[0])["action"] == "record_voice"


@pytest.mark.asyncio
async def test_telegram_typing_swallows_transport_failure(fake_httpx):
    fake_httpx.routes = {"sendChatAction": httpx.HTTPError("down")}
    ok = await TelegramChannel(TG).send_typing("42")   # must NOT raise
    assert ok is False


@pytest.mark.asyncio
async def test_telegram_typing_reports_false_on_non_2xx(fake_httpx):
    from tests.conftest import FakeResponse
    fake_httpx.routes = {"sendChatAction": FakeResponse(status=429)}
    assert await TelegramChannel(TG).send_typing("42") is False


# ── Evolution (WhatsApp) ────────────────────────────────────────────────────
# The provider's sendPresence schema (v2.3.7): required {number, presence, delay}, presence enum.
_PRESENCE_ENUM = {"unavailable", "available", "composing", "recording", "paused"}


@pytest.mark.asyncio
async def test_evolution_typing_posts_send_presence(fake_httpx):
    ok = await EvolutionChannel(EVO).send_typing("5511999@s.whatsapp.net")
    assert ok is True
    calls = [c for c in fake_httpx.calls if "sendPresence" in c["url"]]
    assert len(calls) == 1
    body = body_of(calls[0])
    # Pinned against the v2.3.7 schema: all three required fields, presence in the enum.
    assert set(body) == {"number", "presence", "delay"}
    assert body["number"] == "5511999"
    assert body["presence"] == "composing"
    assert body["presence"] in _PRESENCE_ENUM
    # ``delay`` must be a positive int strictly below the read timeout, or a healthy call
    # read-times-out and is misread as a transport failure (see _TYPING_PRESENCE_DELAY_MS).
    from cogno_gateway.evolution import _TYPING_PRESENCE_DELAY_MS, _TYPING_TIMEOUT_SECONDS
    assert body["delay"] == _TYPING_PRESENCE_DELAY_MS
    assert isinstance(body["delay"], int) and body["delay"] > 0
    assert body["delay"] < _TYPING_TIMEOUT_SECONDS * 1000


@pytest.mark.asyncio
async def test_evolution_typing_logs_status_on_4xx_and_returns_false(fake_httpx, caplog):
    import logging

    from tests.conftest import FakeResponse
    fake_httpx.routes = {"sendPresence": FakeResponse(status=400)}
    with caplog.at_level(logging.WARNING, logger="cogno_gateway.evolution"):
        ok = await EvolutionChannel(EVO).send_typing("5511999@s.whatsapp.net")
    assert ok is False
    recs = [r for r in caplog.records if "typing_failed" in r.getMessage()]
    assert len(recs) == 1
    line = recs[0].getMessage()
    assert "event=typing_failed" in line
    assert "status=400" in line               # the int status, nothing else about the response
    # No body, no number, no header secret in the line.
    assert "5511999" not in line
    assert "APIKEY" not in line


@pytest.mark.asyncio
async def test_evolution_typing_recording_variant(fake_httpx):
    await EvolutionChannel(EVO).send_typing("5511999@s.whatsapp.net", recording=True)
    body = body_of([c for c in fake_httpx.calls if "sendPresence" in c["url"]][0])
    assert body["presence"] == "recording"


@pytest.mark.asyncio
async def test_evolution_typing_keeps_lid_jid(fake_httpx):
    await EvolutionChannel(EVO).send_typing("12345@lid")
    body = body_of([c for c in fake_httpx.calls if "sendPresence" in c["url"]][0])
    assert body["number"] == "12345@lid"          # a hidden-phone sender keeps its full JID


@pytest.mark.asyncio
async def test_evolution_typing_swallows_transport_failure(fake_httpx):
    fake_httpx.routes = {"sendPresence": httpx.HTTPError("down")}
    assert await EvolutionChannel(EVO).send_typing("5511999@s.whatsapp.net") is False


# ── Channels with no typing surface ─────────────────────────────────────────
@pytest.mark.asyncio
async def test_web_typing_is_noop(fake_httpx):
    assert await WebChannel().send_typing("sess-1") is False
    assert fake_httpx.calls == []                 # no provider call at all


@pytest.mark.asyncio
async def test_cloud_typing_is_noop(fake_httpx):
    assert await WhatsAppCloudChannel(CLOUD).send_typing("5511999") is False
    assert fake_httpx.calls == []
