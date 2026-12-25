"""A message to somebody who did not just write: to whom, on which channel, and whether it went out."""

import logging
from types import SimpleNamespace

import httpx
import pytest

from cogno_gateway.relay.delivery import DeliveryState
from cogno_gateway.relay.notifier import (ALERT_SOURCES, Address, Notifier, NotifierOptions, REASONS, RoomSend,
                                          SOURCE_CONVERSATION, SOURCE_SYSTEM, Usage, said_outside_a_turn)
from cogno_gateway.types import MediaRef, Mention, Poll, SendResult
from tests.unit.relay_doubles import FakeChannel, FakeRegistry, registered

S = DeliveryState
SECRET = "the secret words"
ROOM = Address("room-55", "telegram")


class People:
    def __init__(self, broken=False):
        self.broken = broken

    async def get(self, tenant_id, user_id):
        if self.broken:
            raise RuntimeError("dsn=postgres://example.com")
        return {("acme", "Quill"): Address("chat-9", "telegram"),
                ("acme", "Blank"): Address("  ", "telegram")}.get((tenant_id, user_id))


class Rig:
    def __init__(self, *answers, name="telegram", registry=None, broken_hooks=False, **more):
        self.channel = FakeChannel(name, *answers)
        self.registry = registry or FakeRegistry(registered(self.channel))
        self.heard = []

        def hook(kind):
            async def _hear(*args):
                self.heard.append((kind, *args))
                if broken_hooks:
                    raise RuntimeError(SECRET)
            return _hear
        given = dict(is_rehearsal=None, directory=People(), address_of=lambda person: person,
                     on_sent=hook("sent"), on_usage=hook("usage"), on_told=hook("told"),
                     keep_note=hook("note"), digest=lambda v: "sha")
        self.notifier = Notifier(self.registry, **{**given, **more})

    def kinds(self):
        return [h[0] for h in self.heard]


# ── to whom ──────────────────────────────────────────────────────────────────────────────────────
async def test_an_alert_goes_to_where_the_directory_says():
    rig = Rig()
    outcome = await rig.notifier.alert("acme", "Quill", SECRET)
    assert outcome.state is S.SENT and outcome.reached and outcome.reason == ""
    ((to, message),) = rig.channel.sent
    assert (to, message.text, message.pace) == ("chat-9", SECRET, False)
    assert rig.heard[-1] == ("told", "acme", "chat-9", "telegram")
    assert rig.heard[0][1].chars == len(SECRET) and rig.heard[0][1].kind == "text"


@pytest.mark.parametrize("ask, reason", [
    (lambda n: n.alert("acme", "", "x"), "no_recipient"),
    (lambda n: n.alert(" ", "Quill", "x"), "no_tenant"),
    (lambda n: n.alert(None, "Quill", "x"), "no_tenant"),
    (lambda n: n.alert("acme", "Nobody", "x"), "no_identity"),
    (lambda n: n.alert("other", "Quill", "x"), "no_identity"),
    (lambda n: n.alert("acme", "Blank", "x"), "no_recipient"),
    (lambda n: n.alert("acme", "Quill", ""), "nothing_to_send"),
    (lambda n: n.alert("acme", "Quill", "x", audio=b"clip"), "audio_takes_no_text"),
    (lambda n: n.to_person("acme", ROOM, ""), "nothing_to_send"),
    (lambda n: n.to_person("", ROOM, "x"), "no_tenant"),
    (lambda n: n.to_person(None, ROOM, "x"), "no_tenant"),
    (lambda n: n.to_person("acme", Address("", "telegram"), "x"), "no_recipient"),
    (lambda n: n.to_person("acme", Address(None, "telegram"), "x"), "no_recipient"),
    (lambda n: n.to_person("acme", Address("room-55"), "x"), "no_provider"),
    (lambda n: n.to_person("acme", Address("room-55", "whatsapp"), "x"), "no_channel"),
    (lambda n: n.to_room("acme", ROOM, ""), "nothing_to_send"),
    (lambda n: n.clip_to_room("acme", ROOM, b"", "opus"), "nothing_to_send"),
    (lambda n: n.send_poll("acme", ROOM, question="?", options=["a", ""]), "poll_needs_options"),
    (lambda n: n.send_poll("acme", ROOM, question="?", options=None), "poll_needs_options"),
    (lambda n: n.to_room("acme", Address("room-55", "telegram", "gone"), "x"), "stale_channel_key"),
], ids=lambda v: v if isinstance(v, str) else "")
async def test_what_is_never_sent(ask, reason):
    rig = Rig()
    outcome = await ask(rig.notifier)
    assert (outcome.state, outcome.reason, outcome.reached) == (S.NOT_SENT, reason, False)
    assert reason in REASONS and rig.channel.sent == [] and rig.kinds() == []


async def test_without_a_directory_or_with_a_broken_one_nobody_is_alerted():
    for more, reason in ((dict(directory=None), "no_identity"), (dict(address_of=None), "no_identity"),
                         (dict(directory=People(broken=True)), "directory_failed"),
                         (dict(address_of=lambda p: "chat-9"), "no_recipient"),
                         (dict(address_of=lambda p: 1 / 0), "directory_failed")):
        rig = Rig(**more)
        outcome = await rig.notifier.alert("acme", "Quill", "x", note="n")
        assert (outcome.reason, rig.channel.sent, rig.heard) == (reason, [], [])


# ── on which channel ─────────────────────────────────────────────────────────────────────────────
async def test_an_address_with_no_provider_is_a_guess_only_when_the_host_says_so():
    first = FakeChannel("whatsapp")
    registry = FakeRegistry(first=registered(first))
    assert (await Rig(registry=registry).notifier.to_person("acme", Address("9"), "x")).reason == "no_provider"
    for flag, sent in ((1, 0), (True, 1)):
        rig = Rig(registry=registry, options=NotifierOptions(first_channel_when_unknown=flag))
        await rig.notifier.to_person("acme", Address("9"), "x")
        assert len(first.sent) == sent
    foreign = FakeRegistry(first=registered(first, tenant="other"))
    rig = Rig(registry=foreign, options=NotifierOptions(first_channel_when_unknown=True))
    assert (await rig.notifier.to_person("acme", Address("9"), "x")).reason == "other_company"
    rig = Rig(registry=foreign, options=NotifierOptions(first_channel_when_unknown=True,
                                                        any_channel_of_the_company=True))
    assert await rig.notifier.to_person("acme", Address("9"), "x")
    rig = Rig(registry=FakeRegistry(), options=NotifierOptions(first_channel_when_unknown=True))
    assert (await rig.notifier.to_person("acme", Address("9"), "x")).reason == "no_channel"


async def test_the_channel_has_to_be_of_the_company_and_of_the_family():
    chat = FakeChannel("telegram")
    for reg, reason in ((registered(chat, tenant="other", provider="whatsapp"), "other_company"),
                        (registered(chat, provider="whatsapp"), "other_family")):
        strict = Rig(registry=FakeRegistry(reg))
        outcome = await strict.notifier.to_person("acme", Address("9", "whatsapp"), "x")
        assert outcome.reason == reason and chat.sent == []
        flag = Rig(registry=FakeRegistry(reg), options=NotifierOptions(any_channel_of_the_company=1))
        assert (await flag.notifier.to_person("acme", Address("9", "whatsapp"), "x")).reason == reason
    loose = Rig(registry=FakeRegistry(reg), options=NotifierOptions(any_channel_of_the_company=True))
    assert await loose.notifier.to_person("acme", Address("9", "whatsapp"), "x")
    assert len(chat.sent) == 1


async def test_two_providers_of_one_family_are_one():
    cloud = FakeChannel("whatsapp")
    reg = FakeRegistry(registered(cloud, provider="whatsapp_cloud"))
    address = Address("9", "whatsapp_cloud")
    assert (await Rig(registry=reg).notifier.to_person("acme", address, "x")).reason == "other_family"
    rig = Rig(registry=reg, family=lambda p: p.split("_")[0])
    assert await rig.notifier.to_room("acme", address, "x")
    assert rig.heard[0][1].channel == "whatsapp" and rig.notifier.carries_media("acme", address) is True


async def test_a_channel_of_no_company_is_not_for_a_blank_one():
    nobodys = FakeRegistry(keys={"k": registered(FakeChannel("telegram"), tenant="")})
    rig = Rig(registry=nobodys)
    assert rig.notifier.carries_media("", Address("9", "telegram", "k")) is False
    assert not await rig.notifier.to_room("", Address("9", "telegram", "k"), "x")


async def test_a_channel_with_no_name_goes_by_what_it_is_registered_as():
    nameless = FakeChannel("")
    rig = Rig(registry=FakeRegistry(registered(nameless, provider="whatsapp")))
    address = Address("9", "whatsapp")
    assert await rig.notifier.to_room("acme", address, "x")
    assert rig.heard[0][1].channel == "whatsapp" and rig.notifier.carries_media("acme", address) is True


async def test_the_exact_channel_or_none():
    mine, other, theirs = FakeChannel(), FakeChannel(), FakeChannel()
    registry = FakeRegistry(registered(other), keys={"k1": registered(mine),
                                                     "k2": registered(theirs, tenant="other")})
    for options in (NotifierOptions(), NotifierOptions(True, True, True, True, True)):
        rig = Rig(registry=registry, options=options)
        assert await rig.notifier.to_room("acme", Address("room", "telegram", "k1"), "x")
        for key in ("k2", "gone"):
            outcome = await rig.notifier.to_room("acme", Address("room", "telegram", key), "x")
            assert outcome.reason == "stale_channel_key"
    assert (len(mine.sent), len(other.sent), len(theirs.sent)) == (2, 0, 0)
    keyless = SimpleNamespace(for_provider=lambda t, p: registered(other))
    assert Rig(registry=registry).notifier.carries_media("", Address("room", "telegram", "k1")) is False
    outcome = await Rig(registry=keyless).notifier.to_room("acme", Address("room", "telegram", "k1"), "x")
    assert outcome.reason == "stale_channel_key" and other.sent == []


async def test_a_registry_that_fails_or_is_not_there_sends_nothing():
    class Broken:
        def for_provider(self, tenant_id, provider):
            raise RuntimeError(SECRET)
    assert (await Rig(registry=Broken()).notifier.to_person("acme", ROOM, "x")).reason == "registry_failed"
    rig = Rig()
    none = Notifier(None, is_rehearsal=None)
    assert (await none.to_person("acme", ROOM, "x")).reason == "no_channel"
    assert none.carries_media("acme", ROOM) is False
    old = SimpleNamespace(for_tenant=lambda t: registered(rig.channel))
    assert (await Rig(registry=old).notifier.to_person("acme", ROOM, "x")).reason == "no_channel"
    loose = Rig(registry=old, options=NotifierOptions(first_channel_when_unknown=True))
    assert await loose.notifier.to_person("acme", ROOM, "x")


async def test_the_web_widget_has_nobody_to_push_to():
    rig = Rig(name="web")
    address = Address("session", "web")
    outcome = await rig.notifier.to_person("acme", address, "x")
    assert (outcome.state, outcome.reason, rig.channel.sent) == (S.NOT_SENT, "no_push", [])
    assert await Rig(name="web", pushless=frozenset()).notifier.to_person("acme", address, "x")


def test_a_file_goes_only_where_the_provider_downloads_it():
    assert Rig().notifier.carries_media("acme", ROOM) is True
    assert Rig(media_channels=frozenset()).notifier.carries_media("acme", ROOM) is False
    assert Rig().notifier.carries_media("acme", Address("9", "whatsapp")) is False
    assert Rig(name="web").notifier.carries_media("acme", Address("9", "web")) is False


# ── did it go out ────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("answer, state, reason", [
    (SendResult(ok=False, error="403"), S.NOT_SENT, "refused"),
    (httpx.ConnectError("x"), S.NOT_SENT, "refused"),
    (SendResult(ok=False, error=""), S.UNKNOWN, "in_doubt"),
    (httpx.ReadTimeout("x"), S.UNKNOWN, "in_doubt"),
    (None, S.UNKNOWN, "in_doubt")], ids=str)
async def test_a_failed_or_lost_send_is_never_a_delivery(answer, state, reason):
    rig = Rig(answer)
    for outcome in (await rig.notifier.to_room("acme", ROOM, "x"),
                    await rig.notifier.send_poll("acme", ROOM, question="?", options=["a", "b"], room=True)):
        assert (outcome.state, outcome.reason, outcome.reached, bool(outcome)) == (state, reason, True, False)
        assert outcome.answer is answer
        assert outcome.may_retry is (state is S.NOT_SENT)
    assert len(rig.channel.sent) == 2 and rig.heard == []            # asked once each, and nothing counted


async def test_an_unlisted_error_is_a_doubt_unless_the_host_says_otherwise():
    answer = SendResult(ok=False, error="something new")
    assert (await Rig(answer).notifier.to_person("acme", ROOM, "x")).state is S.UNKNOWN
    rig = Rig(answer, options=NotifierOptions(unlisted_is_refused=True))
    assert (await rig.notifier.to_person("acme", ROOM, "x")).state is S.NOT_SENT


async def test_a_rehearsal_goes_nowhere_and_says_so(caplog):
    rig = Rig(is_rehearsal=lambda t: t == "acme")
    with caplog.at_level(logging.INFO):
        for outcome in (await rig.notifier.alert("acme", "Quill", SECRET),
                        await rig.notifier.to_room("acme", ROOM, SECRET),
                        await rig.notifier.clip_to_room("acme", ROOM, b"clip", "opus"),
                        await rig.notifier.send_poll("acme", ROOM, question=SECRET, options=["a", "b"])):
            assert (outcome.state, bool(outcome), outcome.may_retry) == (S.REHEARSED, False, False)
    assert rig.channel.sent == [] and rig.heard == []
    assert caplog.text.count("event=notice_rehearsed") == 4 and SECRET not in caplog.text


async def test_not_knowing_whether_it_is_a_rehearsal_sends_nothing():
    for reader in (lambda t: 1 / 0, lambda t: None, lambda t: "no", lambda t: 0):
        rig = Rig(is_rehearsal=reader)
        assert (await rig.notifier.to_person("acme", ROOM, "x")).reason == "rehearsal_unknown"
        assert rig.channel.sent == []
    rig = Rig(is_rehearsal=lambda t: False)
    assert await rig.notifier.to_person("acme", ROOM, "x")


async def test_a_file_needs_no_text():
    rig = Rig()
    assert await rig.notifier.to_room("acme", ROOM, "", media=[MediaRef(url="https://example.com/p")])


async def test_an_empty_message_is_sent_only_when_the_host_says_so():
    rig = Rig(options=NotifierOptions(send_without_text=1))
    assert (await rig.notifier.to_room("acme", ROOM, "")).reason == "nothing_to_send"
    rig = Rig(options=NotifierOptions(send_without_text=True))
    assert await rig.notifier.to_room("acme", ROOM, "")


# ── what the host hears ──────────────────────────────────────────────────────────────────────────
async def test_a_room_hears_its_own_text_without_the_marks():
    def prepare(channel, text, marks, start):
        assert channel is rig.channel and start == 7
        return text.replace("Sable", "@55"), marks
    rig = Rig(prepare=prepare)
    marks = [Mention("55", "Sable")]
    assert await rig.notifier.to_room("acme", ROOM, "Quill: ask Sable", answered="p1", mentions=marks,
                                      mark_from=7)
    ((_, message),) = rig.channel.sent
    assert (message.text, message.mentions) == ("Quill: ask @55", marks)
    kind, said = rig.heard[0]
    assert kind == "sent" and rig.kinds() == ["sent", "usage"]             # a room is not "told"
    assert (said.tenant_id, said.room, said.channel, said.kind) == ("acme", "room-55", "telegram", "text")
    assert (said.text, said.answered) == ("Quill: ask Sable", "p1")
    assert said.result.message_ids == ["id-1"]
    assert "Sable" not in repr(said) and "room-55" not in repr(said)


async def test_the_names_are_looked_for_from_the_beginning_unless_said():
    starts = []

    def prepare(channel, text, marks, start):
        starts.append(start)
        return text, marks
    await Rig(prepare=prepare).notifier.to_room("acme", ROOM, "x", mentions=[Mention("55", "Sable")])
    assert starts == [0]


async def test_a_notice_that_cannot_be_marked_is_not_sent():
    for prepare in (None, lambda *a: 1 / 0, lambda *a: None):
        rig = Rig(prepare=prepare)
        outcome = await rig.notifier.to_room("acme", ROOM, "x", mentions=[Mention("55", "Sable")])
        assert (outcome.reason, rig.channel.sent) == ("prepare_failed", [])


async def test_a_file_a_clip_and_a_poll_leave_no_text_in_the_room():
    photo = MediaRef(url="https://example.com/p", mime="image/png")
    rig = Rig()
    assert await rig.notifier.to_room("acme", ROOM, "caption", media=[photo])
    assert await rig.notifier.clip_to_room("acme", ROOM, b"clip", "mp3", history="a clip")
    assert await rig.notifier.send_poll("acme", ROOM, question="When?", options=["a", "b", ""],
                                        multiple=1, room=True, answered="p1")
    said = [h[1] for h in rig.heard if h[0] == "sent"]
    assert [(s.kind, s.text, s.history) for s in said] == [("media", "", ""), ("audio", "", "a clip"),
                                                           ("poll", "", "")]
    assert said[2].poll.question == "When?" and said[2].answered == "p1"
    messages = [m for _, m in rig.channel.sent]
    assert messages[0].media == [photo] and messages[0].text == "caption"
    assert (messages[1].audio, messages[1].audio_format) == (b"clip", "mp3")
    assert (messages[2].poll.options, messages[2].poll.multiple) == (("a", "b"), False)
    assert all(m.pace is False for m in messages)
    assert [h[1].kind for h in rig.heard if h[0] == "usage"] == ["media", "audio", "poll"]


async def test_a_person_is_told_and_the_system_asks_nothing():
    assert ALERT_SOURCES == {SOURCE_CONVERSATION, SOURCE_SYSTEM}
    assert [said_outside_a_turn(s) for s in ("conversation", "system", "new", None)] == [True, False, True,
                                                                                       True]
    for source, told in ((SOURCE_CONVERSATION, True), (SOURCE_SYSTEM, False), ("new", True)):
        rig = Rig()
        await rig.notifier.alert("acme", "Quill", "x", source=source)
        assert ("told" in rig.kinds()) is told
    rig = Rig()
    await rig.notifier.to_person("acme", ROOM, "x")
    assert "told" not in rig.kinds()
    await rig.notifier.send_poll("acme", ROOM, question="?", options=["a", "b"])
    assert rig.kinds()[-1] == "told" and rig.channel.sent[-1][1].poll.multiple is False
    await rig.notifier.send_poll("acme", ROOM, question="?", options=["a", "b"], room=1)
    assert "sent" not in rig.kinds()                                        # the literal, or a person


async def test_a_message_that_may_be_there_may_be_answered():
    lost = httpx.ReadTimeout("x")
    rig = Rig(lost)
    await rig.notifier.alert("acme", "Quill", "x")
    assert rig.kinds() == ["told"]
    rig = Rig(lost, options=NotifierOptions(tell_only_when_sent=True))
    await rig.notifier.alert("acme", "Quill", "x")
    assert rig.kinds() == []
    rig = Rig(SendResult(ok=False, error="403"))
    await rig.notifier.alert("acme", "Quill", "x")
    assert rig.kinds() == []


async def test_who_the_person_was_told_through():
    rig = Rig(registry=FakeRegistry(keys={"k": SimpleNamespace(tenant_id="acme", channel=FakeChannel("x"))}))
    address = Address("9", "", "k")
    await rig.notifier.send_poll("acme", address, question="?", options=["a", "b"])
    assert rig.heard[-1] == ("told", "acme", "9", "x")
    rig = Rig(registry=FakeRegistry(keys={"k": registered(FakeChannel("x"), provider="x_cloud")}))
    for provider, told in (("", "x_cloud"), ("x_other", "x_other")):
        await rig.notifier.send_poll("acme", Address("9", provider, "k"), question="?", options=["a", "b"])
        assert rig.heard[-1] == ("told", "acme", "9", told)


async def test_the_note_is_kept_once_the_person_is_found():
    rig = Rig(SendResult(ok=False, error="403"))
    await rig.notifier.alert("acme", "Quill", "x", note="remember", note_category="visit")
    assert rig.heard == [("note", "acme", "Quill", "remember", "visit")]
    rig = Rig()
    await rig.notifier.alert("acme", "Nobody", "x", note="remember")
    assert rig.heard == []


async def test_a_hook_that_fails_never_changes_what_was_sent(caplog):
    rig = Rig(broken_hooks=True)
    outcome = await rig.notifier.alert("acme", "Quill", SECRET, note="n")
    room = await rig.notifier.to_room("acme", ROOM, SECRET)
    assert outcome.state is S.SENT and room.state is S.SENT
    assert rig.kinds() == ["usage", "told", "note", "sent", "usage"]
    assert caplog.text.count("event=notice_hook_failed") == 5 and "error=RuntimeError" in caplog.text
    assert SECRET not in caplog.text

    def not_even_async(*args):
        raise RuntimeError(SECRET)
    rig = Rig(on_usage=not_even_async)
    assert await rig.notifier.to_person("acme", ROOM, "x")


async def test_a_host_with_no_hooks_only_sends(caplog):
    rig = Rig()
    bare = Notifier(rig.registry, is_rehearsal=None, directory=People(), address_of=lambda person: person)
    assert await bare.alert("acme", "Quill", "x", note="n") and await bare.to_room("acme", ROOM, "x")
    assert "notice_hook_failed" not in caplog.text
    plain = Notifier(rig.registry, is_rehearsal=None)
    assert await plain.to_room("acme", ROOM, "x") and await plain.to_person("acme", ROOM, "x")
    assert (await plain.alert("acme", "Quill", "x")).reason == "no_identity"


def test_what_the_host_hears_shows_nobody_in_its_repr():
    poll = Poll(question="q-text", options=("o-one", "o-two"))
    shown = [repr(v) for v in (
        RoomSend("acme", "r-id", "telegram", "poll", "a-result", "the-text", "p-id", "h-line", poll),
        Usage("acme", "r-id", "text", 3), Address("r-id", "telegram", "c-key"))]
    assert not any(w in said for said in shown for w in ("r-id", "a-result", "the-text", "p-id", "h-line",
                                                         "q-text", "o-one", "c-key"))
    assert "kind='poll'" in shown[0] and "chars=3" in shown[1] and "provider='telegram'" in shown[2]


async def test_no_line_has_a_word_an_address_or_an_error_text(caplog):
    with caplog.at_level(logging.DEBUG):
        for answer in (SendResult(ok=True, message_ids=["id-1"]), RuntimeError(SECRET),
                       SendResult(ok=False, error=SECRET)):
            rig = Rig(answer)
            await rig.notifier.alert("acme", "Quill", SECRET)
            await rig.notifier.to_room("acme", ROOM, SECRET)
        await rig.notifier.to_person("acme", Address("9", "A Provider Name"), SECRET)
        rig = Rig(is_rehearsal=lambda t: True)
        await rig.notifier.to_person("acme", Address("room-55", "A Provider Name"), SECRET)
    said = " ".join(r.getMessage() for r in caplog.records if r.name.startswith("cogno_gateway.relay"))
    assert "event=notice_sent" in said and "event=notice_not_sent" in said and "provider=other" in said
    assert not any(w in said for w in (SECRET, "acme", "Quill", "chat-9", "room-55", "Provider Name"))
    assert "room-55" not in repr(ROOM)
