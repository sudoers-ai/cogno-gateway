"""An ``AnimationRef`` goes out as an animation, from its bytes or its address, or the
channel refuses the whole message before any call. ``httpx`` is mocked: nothing is ever sent."""

import base64

import pytest

from cogno_gateway import (
    ANIMATION_UNSUPPORTED,
    AnimationRef,
    ChannelConfig,
    EvolutionChannel,
    MediaRef,
    OutboundMessage,
    TelegramChannel,
    WebChannel,
    WhatsAppCloudChannel,
    animation_kind,
)
from tests.conftest import FakeResponse, body_of

GIF = b"GIF89a" + bytes(20)
MP4 = b"\x00\x00\x00\x18ftypisom" + bytes(8)
WEBP = b"RIFF\x00\x00\x00\x00WEBPVP8X\x0a\x00\x00\x00\x02" + bytes(9) + b"ANIM"
STILL_WEBP = b"RIFF\x00\x00\x00\x00WEBPVP8 " + bytes(20)
URL = "https://media.example.invalid/door.gif"
CAP = "The door opens"


def _evo():
    return EvolutionChannel(ChannelConfig(base_url="http://evo:8080/", token="K", instance="inst1"))


def _tg():
    return TelegramChannel(ChannelConfig(token="BOT123"))


def _cloud():
    return WhatsAppCloudChannel(ChannelConfig(token="A", instance="PHONE_ID", secret="s"))


def _msg(**media):
    return OutboundMessage(media=[AnimationRef(caption=CAP, **media)])


# ── WhatsApp through Evolution ───────────────────────────────────────────────
async def test_evolution_sends_webp_bytes_as_a_ready_made_sticker(fake_httpx):
    fake_httpx.routes = {"/sendSticker/": FakeResponse({"key": {"id": "S1"}})}
    res = await _evo().send("5511@s.whatsapp.net", _msg(data=WEBP))
    assert (res.ok, res.message_ids) == (True, ["S1"])
    assert [c["url"] for c in fake_httpx.calls] == ["http://evo:8080/message/sendSticker/inst1"]
    # ``notConvertSticker``: without it the server flattens base64 to its first frame.
    assert body_of(fake_httpx.calls[0]) == {
        "number": "5511", "sticker": base64.b64encode(WEBP).decode(), "notConvertSticker": True}


async def test_evolution_sends_an_address_for_the_server_to_convert(fake_httpx):
    await _evo().send("5511@s.whatsapp.net", _msg(url=URL + "?v=2"))
    assert [body_of(c) for c in fake_httpx.calls] == [{"number": "5511", "sticker": URL + "?v=2"}]


# ── Telegram ─────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("data, name, mime", [
    (GIF, "animation.gif", "image/gif"), (MP4, "animation.mp4", "video/mp4")])
async def test_telegram_uploads_the_bytes_with_the_caption(fake_httpx, data, name, mime):
    fake_httpx.routes = {"/sendAnimation": FakeResponse({"result": {"message_id": 7}})}
    res = await _tg().send("42", _msg(data=data))
    assert (res.ok, res.message_ids) == (True, ["7"])
    (call,) = fake_httpx.calls
    assert call["url"].endswith("/sendAnimation")
    assert call["data"] == {"chat_id": "42", "caption": CAP}
    assert call["files"] == {"animation": (name, data, mime)}


async def test_telegram_sends_an_address_with_the_caption(fake_httpx):
    await _tg().send("42", _msg(url=URL))
    (call,) = fake_httpx.calls
    assert call["url"].endswith("/sendAnimation")
    assert body_of(call) == {"chat_id": "42", "animation": URL, "caption": CAP}


# ── a clear refusal, before any call ─────────────────────────────────────────
@pytest.mark.parametrize("channel, media", [
    (_evo, {"data": GIF}), (_evo, {"data": STILL_WEBP}), (_evo, {"data": MP4}),
    (_evo, {"url": "https://media.example.invalid/door"}), (_evo, {}),
    (_tg, {"data": WEBP}), (_tg, {"url": "https://media.example.invalid/door.webp"}), (_tg, {}),
    (_cloud, {"data": WEBP}), (_cloud, {"url": URL}),
    (WebChannel, {"data": GIF}), (WebChannel, {"url": URL}),
])
async def test_what_a_channel_cannot_play_is_refused_with_nothing_sent(fake_httpx, channel, media):
    message = _msg(**media)
    message.text = "never sent alone"
    res = await channel().send("42", message)
    assert (res.ok, res.error, res.message_ids) == (False, ANIMATION_UNSUPPORTED, [])
    assert fake_httpx.calls == []


async def test_a_provider_that_refuses_the_file_is_a_failed_send(fake_httpx):
    fake_httpx.routes = {"/sendSticker/": FakeResponse(status=400)}
    res = await _evo().send("5511@s.whatsapp.net", _msg(data=WEBP))
    assert res.ok is False and res.error


# ── controls: a plain ``MediaRef`` changes nothing ───────────────────────────────
async def test_a_gif_in_a_plain_media_ref_is_still_a_document(fake_httpx):
    media = [MediaRef(url=URL, mime="image/gif")]
    await _evo().send("5511@s.whatsapp.net", OutboundMessage(media=media))
    await _tg().send("42", OutboundMessage(media=media))
    evo, tg = fake_httpx.calls
    assert evo["url"].endswith("/sendMedia/inst1") and body_of(evo)["mediatype"] == "document"
    assert tg["url"].endswith("/sendDocument")


def test_the_kind_is_read_from_the_file_not_from_the_declared_type():
    assert animation_kind(AnimationRef(data=GIF, mime="image/webp")) == "gif"
    assert animation_kind(AnimationRef(data=b"<html>", mime="image/gif", url=URL)) == ""


def test_the_bytes_stay_out_of_the_repr():
    assert "GIF89a" not in repr(AnimationRef(data=GIF))
