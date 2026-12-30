"""What each channel can do, asked before an answer is sent."""

from types import SimpleNamespace as Row

import pytest

from cogno_gateway import (
    ChannelConfig,
    EvolutionChannel,
    GroupJoin,
    InboundMessage,
    JoinedMember,
    Membership,
    MessageKind,
    TelegramChannel,
    WebChannel,
    WhatsAppCloudChannel,
)
from cogno_gateway.ingress.capabilities import (
    CARD_ID_CHANNELS,
    CHANNEL_UNKNOWN,
    MEDIA_CAPABLE_CHANNELS,
    channel_display_name,
    channel_reachable,
    extension_for_mime,
    is_group_join,
    is_membership,
    proof_is_a_header,
    provider_inlines_webhook_media,
    reaction_recipient,
    reacts,
    renders_buttons,
    was_forwarded,
)
from cogno_gateway.ingress.registry import ChannelRegistry

ADAPTER = {"telegram": "telegram", "whatsapp_evo": "whatsapp", "whatsapp_cloud": "whatsapp", "web": "web"}


def test_reachable_is_what_the_registry_would_answer():
    fleets = [[], ["telegram"], ["whatsapp_evo"], ["telegram", "web"], ["whatsapp_evo", "whatsapp_cloud"],
              ["telegram", "whatsapp_evo", "web"]]
    for fleet in fleets:
        registry = ChannelRegistry()
        for provider in fleet:
            registry.register(f"door-{provider}", "fern", Row(name=ADAPTER[provider]), provider)
        for stamp in ("WHATSAPP", "whatsapp_evo", "telegram", "WEB", "signal", ""):
            assert channel_reachable(stamp, fleet) is (registry.for_provider("fern", stamp) is not None)


def test_blank_providers_are_no_channel():
    assert channel_reachable("telegram", ["", "web"]) is True
    assert channel_reachable("telegram", ["", ""]) is False


@pytest.mark.parametrize("channel,provider,shown", [
    ("whatsapp", "whatsapp_cloud", True), (" WhatsApp", "META", True), ("whatsapp", "whatsapp_evo", False),
    ("whatsapp", "", False), ("telegram", "", True), ("web", "whatsapp_evo", True),
])
def test_buttons_reach_the_screen(channel, provider, shown):
    assert renders_buttons(channel, provider) is shown


@pytest.mark.parametrize("provider,large", [
    ("whatsapp_evo", True), ("Evolution", True), ("whatsapp", True), ("cloud", False), ("telegram", False),
    ("", False), (None, False), ("signal", False),
])
def test_only_the_unofficial_api_sends_the_file_in_the_webhook(provider, large):
    assert provider_inlines_webhook_media(provider) is large


@pytest.mark.parametrize("provider,header", [
    ("telegram", True), (" Telegram", True), ("web", True), ("whatsapp_evo", True), ("Evolution", True),
    ("whatsapp", True), ("whatsapp_cloud", False), ("cloud", False), ("META", False), ("signal", False),
    ("", False), (None, False),
])
def test_which_provider_proves_a_delivery_by_a_header(provider, header):
    assert proof_is_a_header(provider) is header


@pytest.mark.parametrize("group", [True, False])
def test_reactions(group):
    assert reacts(" Telegram", "", group=group) and not reacts(None, None, group=group)
    assert reacts("whatsapp", "whatsapp_evo", group=group) and reacts("whatsapp", "EVOLUTION", group=group)
    for channel, provider in (("whatsapp", "whatsapp_cloud"), ("whatsapp", "whatsapp"), ("web", "web"),
                              ("", "whatsapp_evo")):
        assert not reacts(channel, provider, group=group)


def test_who_a_reaction_is_addressed_to():
    assert reaction_recipient("whatsapp", "447700900123") == "447700900123" + "@s.whatsapp" + ".net"
    assert reaction_recipient("whatsapp", "77@lid") == "77@lid"
    assert reaction_recipient("telegram", "7700") == "7700"
    assert reaction_recipient("whatsapp", "") == "" and reaction_recipient("whatsapp", None) is None


def test_the_channel_of_a_contact_as_a_person_says_it():
    def named(provider):
        return channel_display_name(Row(extra={"provider": provider}))

    assert (named("WHATSAPP_EVO"), named("telegram"), named("web"), named("signal")) == (
        "WhatsApp", "Telegram", "Web", "Signal")
    assert named(None) == named("") == channel_display_name(Row()) == channel_display_name(Row(extra=None))
    assert named("") == CHANNEL_UNKNOWN == "channel unknown"


def test_extensions():
    assert extension_for_mime("IMAGE/PNG ; charset=x") == ".png" and extension_for_mime("image/webp") == ".webp"
    assert extension_for_mime("image/jpeg") == extension_for_mime("image/jpg") == ".jpg"
    assert extension_for_mime(None) == extension_for_mime("text/html") == ".jpg"


def test_channel_sets():
    assert CARD_ID_CHANNELS == {"telegram"}
    assert MEDIA_CAPABLE_CHANNELS == {"telegram", "whatsapp"}


def test_events_that_are_nobodys_message():
    def event(kind, **more):
        return InboundMessage(channel="telegram", sender="-5", kind=kind, **more)

    joined = event(MessageKind.MEMBERSHIP, membership=Membership(status="joined"))
    guests = event(MessageKind.GROUP_JOIN, group_join=GroupJoin(members=(JoinedMember(user_id="7"),)))
    said = event(MessageKind.TEXT, text="hello")
    left = event(MessageKind.MEMBERSHIP, membership=Membership(status="left"))
    assert [is_membership(m) for m in (joined, left, guests, said, None)] == [True, True, False, False, False]
    assert not is_membership(event(MessageKind.TEXT, membership=Membership(status="joined")))
    assert [is_group_join(m) for m in (joined, guests, said, None)] == [False, True, False, False]
    assert not is_membership(event(MessageKind.MEMBERSHIP, membership=Membership(status="promoted")))
    assert not is_membership(event(MessageKind.MEMBERSHIP))
    assert not is_group_join(event(MessageKind.GROUP_JOIN, group_join=GroupJoin(members=())))
    assert not is_group_join(event(MessageKind.GROUP_JOIN))
    assert not is_group_join(event(MessageKind.TEXT, group_join=GroupJoin(members=(JoinedMember("7"),))))


# ── a message that was passed on ──
CONFIG = ChannelConfig(token="t", base_url="https://api.example.test", instance="one")


def by_evolution(message, kind="extendedTextMessage", **beside):
    return EvolutionChannel(CONFIG).parse_inbound({"event": "messages.upsert", "data": {
        "key": {"remoteJid": "77@lid", "id": "m1"}, "messageType": kind, "message": message, **beside}})


def by_cloud(**fields):
    return WhatsAppCloudChannel(CONFIG).parse_inbound({"entry": [{"changes": [{"value": {"messages": [
        {"from": "77", "id": "m1", "type": "text", "text": {"body": "hi"}, **fields}]}}]}]})


def by_telegram(**fields):
    return TelegramChannel(CONFIG).parse_inbound({"message": {
        "message_id": 1, "chat": {"id": 7, "type": "private"}, "text": "hi", **fields}})


def typed(**context):
    return {"extendedTextMessage": {"text": "hi", "contextInfo": context}}


PASSED_ON = {
    "evolution, in the message": lambda: by_evolution(typed(isForwarded=True)),
    "evolution, by its count alone": lambda: by_evolution(typed(forwardingScore=3)),
    "evolution, in a picture": lambda: by_evolution(
        {"imageMessage": {"caption": "hi", "contextInfo": {"isForwarded": True}}}, "imageMessage"),
    "evolution, beside the message": lambda: by_evolution(
        {"conversation": "hi"}, "conversation", contextInfo={"isForwarded": True}),
    "cloud": lambda: by_cloud(context={"forwarded": True}),
    "cloud, many times": lambda: by_cloud(context={"frequently_forwarded": True}),
    "telegram, its origin": lambda: by_telegram(forward_origin={"type": "user"}),
    "telegram, its date": lambda: by_telegram(forward_date=1),
    "telegram, a person": lambda: by_telegram(forward_from={"id": 8}),
    "telegram, a chat": lambda: by_telegram(forward_from_chat={"id": 9}),
    "telegram, a hidden name": lambda: by_telegram(forward_sender_name="A reader"),
}
WRITTEN_THERE = {
    "evolution": lambda: by_evolution({"conversation": "hi"}, "conversation"),
    "evolution, marks that say no": lambda: by_evolution(typed(isForwarded=False, forwardingScore=0)),
    "evolution, quoting one that was": lambda: by_evolution(typed(
        stanzaId="m0", quotedMessage=typed(isForwarded=True))),
    "cloud": lambda: by_cloud(),
    "cloud, an answer": lambda: by_cloud(context={"from": "78", "id": "m0"}),
    "telegram": lambda: by_telegram(),
    "telegram, quoting one that was": lambda: by_telegram(
        reply_to_message={"message_id": 0, "text": "hi", "forward_date": 1}),
    "web": lambda: WebChannel().parse_inbound({"session_id": "7", "message": "forward_date"}),
}


@pytest.mark.parametrize("said", sorted(PASSED_ON))
def test_the_provider_marks_a_message_that_was_passed_on(said):
    assert was_forwarded(PASSED_ON[said]()) is True


@pytest.mark.parametrize("said", sorted(WRITTEN_THERE))
def test_a_message_with_no_mark_was_written_there(said):
    assert was_forwarded(WRITTEN_THERE[said]()) is False


class Unreadable(dict):
    def get(self, *_):
        raise RuntimeError("no such field")


@pytest.mark.parametrize("raw", [
    None, "forwarded", 7, [{"forward_date": 1}], {"message": [typed(isForwarded=True)]},
    {"message": {"extendedTextMessage": ["isForwarded"]}},
    {"message": {"extendedTextMessage": {"contextInfo": ["isForwarded"]}}},
    {"contextInfo": [{"isForwarded": True}]}, {"context": "forwarded"}, Unreadable(forward_date=1),
    {"message": {"a": Unreadable()}}, {"context": Unreadable()},
], ids=["none", "a text", "a number", "a list", "a list for the message", "a list for its text",
        "a list for its context", "a list beside it", "a text for the context", "one that raises",
        "a part that raises", "a context that raises"])
def test_a_payload_that_is_not_as_expected_has_no_mark(raw):
    assert was_forwarded(InboundMessage("whatsapp", "s", raw=raw)) is False


def test_something_that_is_no_message_has_no_mark():
    assert was_forwarded(None) is False and was_forwarded(Row()) is False
