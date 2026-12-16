"""Unit tests for the EvolutionChannel (WhatsApp) — parse + send with fake httpx."""

import base64

import pytest

from cogno_gateway import (
    ChannelConfig,
    EvolutionChannel,
    GatewayError,
    MediaRef,
    MessageKind,
    OutboundMessage,
    OwnMessage,
    Poll,
)
from tests.conftest import FakeResponse, body_of

CFG = ChannelConfig(base_url="http://evo:8080/", token="APIKEY", instance="inst1")


def _ch():
    return EvolutionChannel(CFG)


def _upsert(**data):
    return {"event": "messages.upsert", "data": data}


def test_requires_full_config():
    with pytest.raises(GatewayError):
        EvolutionChannel(ChannelConfig(base_url="x"))


def test_verify():
    ch = EvolutionChannel(ChannelConfig(base_url="http://evo:8080/", token="APIKEY",
                                        instance="inst1", secret="sek"))
    assert ch.verify(headers={"apikey": "sek"}, body=b"") is True
    assert ch.verify(headers={"apikey": "wrong"}, body=b"") is False
    # fail-closed by DEFAULT now: no secret → reject (opt out with require_secret=False)
    assert _ch().verify(headers={}, body=b"") is False
    assert EvolutionChannel(ChannelConfig(base_url="http://evo:8080/", token="APIKEY",
                                          instance="inst1", require_secret=False)
                            ).verify(headers={}, body=b"") is True


def test_parse_conversation():
    msg = _ch().parse_inbound(_upsert(
        key={"remoteJid": "5511@s.whatsapp.net", "fromMe": False, "id": "M1"},
        messageType="conversation", message={"conversation": "oi"}))
    assert msg.kind == MessageKind.TEXT and msg.text == "oi"
    assert msg.sender == "5511@s.whatsapp.net" and msg.message_id == "M1"


def test_parse_extended_text():
    msg = _ch().parse_inbound(_upsert(
        key={"remoteJid": "5511@s.whatsapp.net", "id": "M2"},
        messageType="extendedTextMessage",
        message={"extendedTextMessage": {"text": "olá"}}))
    assert msg.text == "olá"


def test_parse_reaction():
    msg = _ch().parse_inbound(_upsert(
        key={"remoteJid": "5511@s.whatsapp.net", "id": "M3"},
        message={"reactionMessage": {"text": "🔥", "key": {"id": "TARGET"}}}))
    assert msg.kind == MessageKind.REACTION
    assert msg.reaction.emoji == "🔥" and msg.reaction.target_message_id == "TARGET"


def test_parse_media():
    msg = _ch().parse_inbound(_upsert(
        key={"remoteJid": "5511@s.whatsapp.net", "id": "M4"},
        messageType="imageMessage",
        message={"imageMessage": {"caption": "foto", "mimetype": "image/jpeg"}}))
    assert msg.kind == MessageKind.IMAGE and msg.text == "foto"
    assert msg.media.ref == "M4"


def test_parse_buttons_and_list_response():
    btn = _ch().parse_inbound(_upsert(
        key={"remoteJid": "5511@s.whatsapp.net", "id": "M"},
        message={"buttonsResponseMessage": {"selectedButtonId": "yes",
                                            "selectedDisplayText": "Sim"}}))
    assert btn.kind == MessageKind.INTERACTIVE and btn.selection.id == "yes"
    lst = _ch().parse_inbound(_upsert(
        key={"remoteJid": "5511@s.whatsapp.net", "id": "M"},
        message={"listResponseMessage": {"title": "Opção A",
                                         "singleSelectReply": {"selectedRowId": "row1"}}}))
    assert lst.selection.id == "row1" and lst.text == "Opção A"


async def test_send_buttons(fake_httpx):
    from cogno_gateway import Button
    fake_httpx.routes = {"sendButtons": FakeResponse({"key": {"id": "B1"}})}
    await _ch().send("5511@s.whatsapp.net",
                     OutboundMessage(text="Confirma?", buttons=[Button("yes", "Sim")]))
    b = body_of([c for c in fake_httpx.calls if "sendButtons" in c["url"]][0])
    assert b["buttons"][0] == {"type": "reply", "displayText": "Sim", "id": "yes"}


async def test_send_list(fake_httpx):
    from cogno_gateway import Button, ListMenu, ListSection
    fake_httpx.routes = {"sendList": FakeResponse({"key": {"id": "L1"}})}
    menu = ListMenu(button="Menu", sections=[ListSection("Serviços", [
        Button("corte", "Corte"), Button("barba", "Barba"),
        Button("mani", "Manicure"), Button("massa", "Massagem")])])
    await _ch().send("5511@s.whatsapp.net", OutboundMessage(text="Escolha:", list_menu=menu))
    b = body_of([c for c in fake_httpx.calls if "sendList" in c["url"]][0])
    assert b["buttonText"] == "Menu"
    assert b["sections"][0]["rows"][0] == {"rowId": "corte", "title": "Corte", "description": ""}


async def test_send_poll(fake_httpx):
    fake_httpx.routes = {"sendPoll": FakeResponse({"key": {"id": "P1"}})}
    res = await _ch().send("5511@s.whatsapp.net",
                           OutboundMessage(poll=Poll("Qual turno prefere?", ("Manhã", "Tarde"))))
    assert res.ok is True and res.message_ids == ["P1"]
    calls = [c for c in fake_httpx.calls if "sendPoll" in c["url"]]
    assert len(calls) == 1
    assert body_of(calls[0]) == {"number": "5511", "name": "Qual turno prefere?",
                                 "selectableCount": 1, "values": ["Manhã", "Tarde"]}


async def test_send_poll_multiple_sets_selectable_count(fake_httpx):
    fake_httpx.routes = {"sendPoll": FakeResponse({"key": {"id": "P2"}})}
    await _ch().send("5511@s.whatsapp.net",
                     OutboundMessage(poll=Poll("Qual turno prefere?",
                                               ("Manhã", "Tarde", "Noite"), multiple=True)))
    b = body_of([c for c in fake_httpx.calls if "sendPoll" in c["url"]][0])
    assert b["selectableCount"] == 3 and b["values"] == ["Manhã", "Tarde", "Noite"]


async def test_send_text_then_poll_order(fake_httpx):
    fake_httpx.routes = {"sendText": FakeResponse({"key": {"id": "T1"}}),
                         "sendPoll": FakeResponse({"key": {"id": "P3"}})}
    await _ch().send("5511@s.whatsapp.net",
                     OutboundMessage(text="Escolha:", poll=Poll("Qual turno prefere?",
                                                                ("Manhã", "Tarde"))))
    endpoints = [c["url"].rsplit("/", 2)[1] for c in fake_httpx.calls]
    # the text goes out FIRST, then the poll — and no list/buttons body is emitted.
    assert endpoints == ["sendText", "sendPoll"]


@pytest.mark.parametrize("options, multiple", [
    (("Manhã",), False),                                  # too few (1)
    (tuple(f"o{i}" for i in range(13)), False),           # too many (13)
    (("Manhã", "manhã"), False),                          # duplicate, case-insensitive
    (("Manhã", "   "), False),                            # blank option
])
async def test_send_poll_validation_raises_before_http(fake_httpx, options, multiple):
    with pytest.raises(ValueError) as exc:
        OutboundMessage(poll=Poll("Qual turno prefere?", options, multiple=multiple))
    # the message is FIXED and echoes neither the question nor an option.
    assert "Qual turno" not in str(exc.value) and "Manhã" not in str(exc.value)
    assert fake_httpx.calls == []


def test_poll_rejects_empty_question():
    with pytest.raises(ValueError) as exc:
        Poll("   ", ("Manhã", "Tarde"))
    assert "Manhã" not in str(exc.value)


def test_ignores_from_me_groups_and_non_upsert():
    ch = _ch()
    assert ch.parse_inbound(_upsert(key={"remoteJid": "x", "fromMe": True})) is None
    assert ch.parse_inbound(_upsert(key={"remoteJid": "123@g.us"})) is None
    assert ch.parse_inbound({"event": "presence.update"}) is None


# ── presence.update (typing/recording) ──────────────────────────────────────────────

JID = "5511999999999@s.whatsapp.net"

# The shape below is NOT assumed — it was read off the running provider on 2026-08-23:
#
#   baileys/lib/Types/Events.d.ts   'presence.update': { id: string;
#                                                        presences: { [participant]: PresenceData } }
#   baileys/lib/Types/…             PresenceData.lastKnownPresence: WAPresence
#   WAPresence                      'unavailable'|'available'|'composing'|'recording'|'paused'
#
# and Evolution forwards that payload UNCHANGED — its handler is
# ``const payload = events['presence.update']; … sendDataWebhook(Events.PRESENCE_UPDATE, payload)``,
# with its own group filter reading ``payload.id.includes('@g.us')``, which is why the parser
# checks the same field the same way. The five states below are therefore the COMPLETE domain,
# not a sample: a sixth would be a provider change, and this test is where it should surface.
def _presence(state, *, jid=JID, key=None):
    return {"event": "presence.update", "instance": "cogno_t",
            "data": {"id": jid, "presences": {key or jid: {"lastKnownPresence": state}}}}


def test_presence_is_parsed_by_its_OWN_method_never_as_a_message():
    """The split is the point: a presence update must not acquire a message_id, a dedup claim
    or a turn. ``parse_inbound`` keeps rejecting it (pinned above) and this is the only door."""
    ch = _ch()
    ev = ch.parse_presence(_presence("composing"))
    assert ev is not None and ev.sender == JID and ev.state == "composing"
    assert ch.parse_inbound(_presence("composing")) is None      # still not a message
    assert ch.parse_presence(_upsert(key={"remoteJid": JID})) is None  # …and not the reverse


def test_recording_counts_as_producing_input():
    """A voice note takes longer to make than a sentence takes to type. Treating `recording`
    as idle would fire the turn in the middle of the input that needs the most patience."""
    ch = _ch()
    assert ch.parse_presence(_presence("recording")).is_producing is True
    assert ch.parse_presence(_presence("composing")).is_producing is True
    assert ch.parse_presence(_presence("paused")).is_idle is True
    # online/offline say NOTHING about input — neither predicate may claim them
    for state in ("available", "unavailable"):
        ev = ch.parse_presence(_presence(state))
        assert ev.is_producing is False and ev.is_idle is False, state

    # …and every WAPresence value is accounted for, so a provider adding a sixth cannot slip
    # through as silently "not producing" — which would read as "the contact stopped".
    from cogno_gateway.types import PRESENCE_IDLE, PRESENCE_PRODUCING
    assert set(PRESENCE_PRODUCING) | set(PRESENCE_IDLE) | {"available", "unavailable"} == {
        "unavailable", "available", "composing", "recording", "paused"}


def test_presence_ignores_groups_and_unreadable_shapes():
    ch = _ch()
    assert ch.parse_presence(_presence("composing", jid="123@g.us")) is None
    assert ch.parse_presence({"event": "messages.upsert"}) is None
    assert ch.parse_presence({"event": "presence.update", "data": {}}) is None
    assert ch.parse_presence(_presence("")) is None
    # keyed by a normalised jid → the sole entry is unambiguous, so read it
    ok = ch.parse_presence(_presence("composing", key="5511999999999@c.us"))
    assert ok is not None and ok.state == "composing"
    # …but several entries with no match is a GROUP shape: refuse rather than guess, or one
    # member's typing would hold another conversation's turn open.
    many = {"event": "presence.update",
            "data": {"id": JID, "presences": {"a@s.whatsapp.net": {"lastKnownPresence": "composing"},
                                              "b@s.whatsapp.net": {"lastKnownPresence": "paused"}}}}
    assert ch.parse_presence(many) is None


# ── parse_own_message (a fromMe messages.upsert, from another device) ──────────────

def test_parse_own_message_reads_a_phone_reply():
    """A fromMe text — a person answering from a phone — becomes an OwnMessage, while the inbound
    door keeps refusing the very same payload (one message, one door)."""
    ch = _ch()
    payload = _upsert(
        key={"remoteJid": JID, "fromMe": True, "id": "OWN1"},
        message={"conversation": "I'll take it from here"},
        messageType="conversation", source="android")
    own = ch.parse_own_message(payload)
    assert isinstance(own, OwnMessage)
    assert own.channel == "whatsapp"
    assert own.sender == JID
    assert own.message_id == "OWN1"
    assert own.kind is MessageKind.TEXT
    assert own.text == "I'll take it from here"
    assert own.source == "android"
    # the inbound parser still drops fromMe (its pinned invariant), and the own-message door
    # still refuses a non-fromMe message (that is parse_inbound's)
    assert ch.parse_inbound(payload) is None
    assert ch.parse_own_message(_upsert(
        key={"remoteJid": JID, "fromMe": False, "id": "IN1"},
        message={"conversation": "hi"}, messageType="conversation")) is None


def test_parse_own_message_ignores_group_status_reaction_edit_vote():
    """None of these say "a person is answering this 1:1": a group, a status broadcast, a
    reaction, an edit/delete (protocolMessage) and a poll vote all return None."""
    ch = _ch()
    fm = {"fromMe": True, "id": "X"}
    assert ch.parse_own_message(_upsert(
        key={**fm, "remoteJid": "123@g.us"},
        message={"conversation": "hi"}, messageType="conversation")) is None
    assert ch.parse_own_message(_upsert(
        key={**fm, "remoteJid": "status@broadcast"},
        message={"conversation": "hi"}, messageType="conversation")) is None
    assert ch.parse_own_message(_upsert(
        key={**fm, "remoteJid": JID},
        message={"reactionMessage": {"text": "👍", "key": {"id": "M1"}}},
        messageType="reactionMessage")) is None
    assert ch.parse_own_message(_upsert(
        key={**fm, "remoteJid": JID},
        message={"protocolMessage": {"type": "MESSAGE_EDIT"}},
        messageType="protocolMessage")) is None
    assert ch.parse_own_message(_upsert(
        key={**fm, "remoteJid": JID},
        message={"pollUpdateMessage": {"pollCreationMessageKey": {"id": "P1"}}},
        messageType="pollUpdateMessage")) is None
    assert ch.parse_own_message({"event": "presence.update"}) is None


def test_parse_own_message_keeps_lid_chat():
    """A 1:1 chat addressed by ``@lid`` is KEPT (it is not ``@g.us``): the host maps the lid to
    the stored phone and decides key-matching itself; the pure parser does not resolve it."""
    ch = _ch()
    own = ch.parse_own_message(_upsert(
        key={"remoteJid": "888888888888888@lid", "fromMe": True, "id": "L1"},
        message={"extendedTextMessage": {"text": "on my way"}},
        messageType="extendedTextMessage"))
    assert own is not None
    assert own.sender == "888888888888888@lid"
    assert own.kind is MessageKind.TEXT
    assert own.text == "on my way"


def test_parse_own_message_media_and_other_content_surface():
    """Media surfaces with its kind and a MediaRef; any other content a person can send — a
    created poll included — surfaces as UNKNOWN, because it still means the team is active."""
    ch = _ch()
    img = ch.parse_own_message(_upsert(
        key={"remoteJid": JID, "fromMe": True, "id": "IMG1"},
        message={"imageMessage": {"caption": "the quote", "mimetype": "image/jpeg"}},
        messageType="imageMessage"))
    assert img.kind is MessageKind.IMAGE and img.text == "the quote"
    assert img.media is not None and img.media.ref == "IMG1" and img.media.mime == "image/jpeg"
    poll = ch.parse_own_message(_upsert(
        key={"remoteJid": JID, "fromMe": True, "id": "PC1"},
        message={"pollCreationMessage": {"name": "Pick one"}},
        messageType="pollCreationMessage"))
    assert poll is not None and poll.kind is MessageKind.UNKNOWN


# synthetic jids — a customer, and this account's own number (note-to-self / envelope sender)
_CUSTOMER = "5511888888888@s.whatsapp.net"
_OWN_NUMBER = "5511777777777@s.whatsapp.net"


@pytest.mark.parametrize("message, message_type", [
    ({"conversation": "x"}, "conversation"),
    ({"conversation": None}, "conversation"),
    ({"conversation": 5}, "conversation"),
    ({"extendedTextMessage": None}, "extendedTextMessage"),
    ({"extendedTextMessage": "x"}, "extendedTextMessage"),
    ({"imageMessage": "x"}, "imageMessage"),
    ({"imageMessage": {"caption": None, "mimetype": 7}}, "imageMessage"),
    ("x", "conversation"),
    ({"conversation": "x"}, []),
    ({"conversation": "x"}, {}),
])
def test_parse_own_message_never_raises_on_malformed(message, message_type):
    """A re-delivered webhook with a shapeless body must never raise — the provider retries a 5xx,
    so a parse that threw would be re-posted up to ten times. Every field is read defensively: the
    result is None or an OwnMessage whose string fields are strings, never an exception and never a
    non-string ``text``/``mime``/``url``."""
    ch = _ch()
    # a shapeless envelope itself (not just its message body) must also come back None, never raise
    assert ch.parse_own_message(None) is None
    assert ch.parse_own_message([]) is None
    assert ch.parse_own_message({"event": "messages.upsert", "data": []}) is None
    assert ch.parse_own_message(_upsert(key="x")) is None
    own = ch.parse_own_message(_upsert(
        key={"remoteJid": _CUSTOMER, "fromMe": True, "id": "M"},
        message=message, messageType=message_type))  # must not raise
    if own is not None:
        assert isinstance(own.text, str)
        assert own.media is None or (isinstance(own.media.mime, str)
                                     and isinstance(own.media.url, str))


@pytest.mark.parametrize("mtype, kind", [
    ("imageMessage", MessageKind.IMAGE),
    ("audioMessage", MessageKind.AUDIO),
    ("videoMessage", MessageKind.VIDEO),
    ("documentMessage", MessageKind.DOCUMENT),
    ("stickerMessage", MessageKind.STICKER),
])
def test_parse_own_message_reads_every_media_kind(mtype, kind):
    """Every media kind a person can send from a phone surfaces with its MessageKind and a MediaRef
    keyed by the message id. Audio carries the real voice-note shape (``ptt`` + opus)."""
    ch = _ch()
    sub = ({"ptt": True, "mimetype": "audio/ogg; codecs=opus", "url": "https://x/a.enc"}
           if mtype == "audioMessage"
           else {"caption": "look", "mimetype": "application/octet-stream", "url": "https://x/f"})
    own = ch.parse_own_message(_upsert(
        key={"remoteJid": _CUSTOMER, "fromMe": True, "id": "MED1"},
        message={mtype: sub}, messageType=mtype))
    assert own is not None and own.kind is kind
    assert own.media is not None and own.media.ref == "MED1"
    assert own.media.mime == sub["mimetype"]


def test_parse_own_message_same_key_as_inbound_real_shape():
    """The real 2.3.7 shape: the own-message door reads the SAME conversation key the inbound door
    reads for that person, and refuses a note-to-self, a broadcast list and a channel."""
    ch = _ch()
    inbound = {"event": "messages.upsert", "sender": _OWN_NUMBER, "instance": "inst1",
               "data": {"key": {"remoteJid": _CUSTOMER, "fromMe": False, "id": "IN9",
                                "remoteJidAlt": _CUSTOMER, "addressingMode": "pn"},
                        "pushName": "Customer", "status": "DELIVERY_ACK",
                        "messageType": "conversation", "source": "android",
                        "messageTimestamp": 1700000000,
                        "message": {"conversation": "is it in stock?"}}}
    own_payload = {"event": "messages.upsert", "sender": _OWN_NUMBER, "instance": "inst1",
                   "data": {"key": {"remoteJid": _CUSTOMER, "fromMe": True, "id": "OWN9",
                                    "remoteJidAlt": _CUSTOMER, "addressingMode": "pn"},
                            "pushName": "You", "status": "SERVER_ACK",
                            "messageType": "conversation", "source": "android",
                            "messageTimestamp": 1700000123,
                            "message": {"conversation": "yes, two left"}}}
    inb = ch.parse_inbound(inbound)
    own = ch.parse_own_message(own_payload)
    assert inb is not None and own is not None
    assert own.sender == inb.sender == _CUSTOMER   # same conversation key through both doors
    assert own.text == "yes, two left"
    # a note to self: the conversation IS the envelope's own number
    note = {"event": "messages.upsert", "sender": _OWN_NUMBER,
            "data": {"key": {"remoteJid": _OWN_NUMBER, "fromMe": True, "id": "N1"},
                     "messageType": "conversation", "message": {"conversation": "todo"}}}
    assert ch.parse_own_message(note) is None
    # a broadcast list, a channel, and a jid with no routable server are not a 1:1 a person answered
    for jid in ("123@broadcast", "abc@newsletter", "no-server-jid"):
        assert ch.parse_own_message(_upsert(
            key={"remoteJid": jid, "fromMe": True, "id": "B1"},
            message={"conversation": "hi"}, messageType="conversation")) is None


def test_parse_own_message_bare_context_type_is_none():
    """A messageType with nothing a person "said" — empty, or the literal "unknown" (a
    messageContextInfo-only upsert) — is None, not a pause. A created poll (a real content type)
    still surfaces as UNKNOWN, because the team is active."""
    ch = _ch()
    for mtype in ("", "unknown"):
        assert ch.parse_own_message(_upsert(
            key={"remoteJid": _CUSTOMER, "fromMe": True, "id": "U1"},
            message={"messageContextInfo": {}}, messageType=mtype)) is None
    poll = ch.parse_own_message(_upsert(
        key={"remoteJid": _CUSTOMER, "fromMe": True, "id": "PC9"},
        message={"pollCreationMessage": {"name": "Pick"}}, messageType="pollCreationMessage"))
    assert poll is not None and poll.kind is MessageKind.UNKNOWN


def test_parse_own_message_carries_the_message_timestamp():
    """messageTimestamp rides on OwnMessage as whole UNIX seconds (0 when absent or unreadable), so
    a host can ignore an old reply the provider re-delivers on reconnect and otherwise fall back to
    the arrival time."""
    ch = _ch()

    def own(**extra):
        return ch.parse_own_message(_upsert(
            key={"remoteJid": _CUSTOMER, "fromMe": True, "id": "T1"},
            message={"conversation": "hi"}, messageType="conversation", **extra))

    assert own(messageTimestamp=1700000000).timestamp == 1700000000   # int seconds, verbatim
    assert own(messageTimestamp="1700000000").timestamp == 1700000000  # numeric string
    assert own(messageTimestamp=None).timestamp == 0                   # present but null
    assert own(messageTimestamp="nope").timestamp == 0                 # unreadable
    assert own().timestamp == 0                                        # absent field entirely
    assert own(messageTimestamp=-5).timestamp == 0                     # negative int
    assert own(messageTimestamp=True).timestamp == 0                   # a bool is not a time
    assert own(messageTimestamp={"low": 1700000000, "high": 0,
                                 "unsigned": False}).timestamp == 0    # a Long object, not a number
    assert own(messageTimestamp=float("inf")).timestamp == 0           # non-finite float
    assert own(messageTimestamp="²").timestamp == 0                    # digit but not decimal


def test_only_evolution_advertises_presence():
    """The capability is a Protocol, not a flag, so the channel matrix is checkable. Telegram
    cannot satisfy it: the Bot API has no update type for a USER typing."""
    from cogno_gateway import PresenceAwareChannel, TelegramChannel
    assert isinstance(_ch(), PresenceAwareChannel)
    assert not isinstance(TelegramChannel.__new__(TelegramChannel), PresenceAwareChannel)


async def test_send_text_strips_jid_suffix(fake_httpx):
    fake_httpx.routes = {"sendText": FakeResponse({"key": {"id": "OUT1"}})}
    res = await _ch().send("5511999@s.whatsapp.net", OutboundMessage(text="hi"))
    assert res.ok and res.message_ids == ["OUT1"]
    send = [c for c in fake_httpx.calls if "sendText" in c["url"]][0]
    assert body_of(send)["number"] == "5511999"   # @s.whatsapp.net stripped


async def test_send_audio_base64(fake_httpx):
    fake_httpx.routes = {"sendWhatsAppAudio": FakeResponse({"key": {"id": "A1"}})}
    await _ch().send("5511@s.whatsapp.net", OutboundMessage(audio=b"OPUS"))
    audio = [c for c in fake_httpx.calls if "sendWhatsAppAudio" in c["url"]][0]
    assert base64.b64decode(body_of(audio)["audio"]) == b"OPUS"


async def test_send_media(fake_httpx):
    await _ch().send("5511@s.whatsapp.net", OutboundMessage(media=[MediaRef(url="http://x/d.pdf")]))
    media = [c for c in fake_httpx.calls if "sendMedia" in c["url"]]
    assert media and body_of(media[0])["media"] == "http://x/d.pdf"


async def test_send_returns_error_on_http_failure(fake_httpx):
    fake_httpx.routes = {"sendText": FakeResponse(status=500)}
    res = await _ch().send("5511@s.whatsapp.net", OutboundMessage(text="hi"))
    assert res.ok is False and "500" in res.error


async def test_fetch_media_decodes_base64(fake_httpx):
    fake_httpx.routes = {"getBase64": FakeResponse(
        {"base64": base64.b64encode(b"IMG").decode()})}
    data = await _ch().fetch_media(MediaRef(ref="M4"))
    assert data == b"IMG"


async def test_send_reaction_failure_is_reported(fake_httpx):
    from cogno_gateway import Reaction
    fake_httpx.routes = {"/sendReaction/": FakeResponse(status=500)}
    res = await _ch().send("5511@s.whatsapp.net",
                           OutboundMessage(reaction=Reaction("👍", "MSG1")))
    assert res.ok is False and "500" in res.error


async def test_a_private_reaction_sends_no_participant(fake_httpx):
    """A 1:1 reaction leaves ``author`` at its default, so the body carries no ``participant`` —
    byte for byte the request of before the field existed."""
    from cogno_gateway import Reaction
    fake_httpx.routes = {"/sendReaction/": FakeResponse({"key": {"id": "OUT"}})}
    await _ch().send("5511@s.whatsapp.net",
                     OutboundMessage(reaction=Reaction("👍", "MSG1")))
    call = [c for c in fake_httpx.calls if "sendReaction" in c["url"]][0]
    assert body_of(call) == {"key": {"remoteJid": "5511@s.whatsapp.net", "fromMe": False,
                                     "id": "MSG1"}, "reaction": "👍"}


async def test_a_group_reaction_carries_the_author_as_participant(fake_httpx):
    """In a group the key gains ``participant`` (the author JID), so Baileys can match the message
    to react to; the recipient is the group JID."""
    from cogno_gateway import Reaction
    fake_httpx.routes = {"/sendReaction/": FakeResponse({"key": {"id": "OUT"}})}
    group = "120363000000000001@g.us"
    await _ch().send(group,
                     OutboundMessage(reaction=Reaction("👍", "MSG1",
                                                        author="5511900000001@s.whatsapp.net")))
    call = [c for c in fake_httpx.calls if "sendReaction" in c["url"]][0]
    assert body_of(call) == {
        "key": {"remoteJid": group, "fromMe": False, "id": "MSG1",
                "participant": "5511900000001@s.whatsapp.net"},
        "reaction": "👍"}


async def test_send_media_failure_is_reported(fake_httpx):
    fake_httpx.routes = {"/sendMedia/": FakeResponse(status=500)}
    res = await _ch().send("5511@s.whatsapp.net",
                           OutboundMessage(media=[MediaRef(url="http://x/f.pdf")]))
    assert res.ok is False and "500" in res.error


async def test_send_media_success_appends_id(fake_httpx):
    fake_httpx.routes = {"/sendMedia/": FakeResponse({"key": {"id": "DOC1"}})}
    res = await _ch().send("5511@s.whatsapp.net",
                           OutboundMessage(media=[MediaRef(url="http://x/f.pdf")]))
    assert res.ok is True and "DOC1" in res.message_ids


async def test_send_to_lid_recipient_keeps_full_jid(fake_httpx):
    # A @lid (hidden-phone) sender: the bare digits don't route — the full JID must go out.
    fake_httpx.routes = {"/sendText/": FakeResponse({"key": {"id": "L1"}})}
    await _ch().send("123456789@lid", OutboundMessage(text="oi"))
    assert body_of(fake_httpx.calls[0])["number"] == "123456789@lid"
    # control: a phone JID still goes as the plain number
    fake_httpx.calls.clear()
    await _ch().send("5511988887777@s.whatsapp.net", OutboundMessage(text="oi"))
    assert body_of(fake_httpx.calls[0])["number"] == "5511988887777"


# ── require_secret (security audit 2026-08-04) ───────────────────────────────
def _evo_cfg(**kw):
    return ChannelConfig(token="K", base_url="https://evo.local", instance="i1", **kw)


def test_verify_fails_closed_without_secret_by_default():
    # 2026-11: a provider webhook rejects by default when no secret is configured — anyone who
    # learns the URL could otherwise forge a delivery.
    assert EvolutionChannel(_evo_cfg()).verify(headers={}, body=b"") is False


def test_verify_open_when_require_secret_opted_out():
    # The explicit opt-out recovers the old open behaviour (dev/demo).
    assert EvolutionChannel(_evo_cfg(require_secret=False)).verify(headers={}, body=b"") is True


def test_verify_fails_closed_when_secret_required():
    assert EvolutionChannel(_evo_cfg(require_secret=True)).verify(headers={}, body=b"") is False


def test_verify_rejects_missing_header_when_secret_set():
    """The forged-delivery case the secret exists for: attacker knows the URL, not the
    header. No ``apikey``/``authorization`` at all must fail, not just a wrong one."""
    assert EvolutionChannel(_evo_cfg(secret="sek")).verify(headers={}, body=b"") is False


def test_verify_rejects_empty_header_value():
    """An empty ``apikey`` is what a clobbered webhook record ({"apikey": ""}) delivers on
    every message — it must compare as wrong, never as "no header, skip the check"."""
    assert EvolutionChannel(_evo_cfg(secret="sek")).verify(
        headers={"apikey": ""}, body=b"") is False


def test_verify_accepts_authorization_fallback():
    ch = EvolutionChannel(_evo_cfg(secret="sek"))
    assert ch.verify(headers={"authorization": "sek"}, body=b"") is True
    assert ch.verify(headers={"authorization": "wrong"}, body=b"") is False
