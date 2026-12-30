"""A turn nobody asked for, whole: when it speaks, and every way in which it does not. One room of an
allotment club, played line by line over a store in memory, and one fact changed at a time."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from types import SimpleNamespace

import pytest

from cogno_gateway import ChannelConfig, TelegramChannel
from cogno_gateway.rooms.buffer import RoomLine
from cogno_gateway.rooms.history import repeats_a_bot_line
from cogno_gateway.rooms.live import turn as module
from cogno_gateway.rooms.live.brakes import Brakes, RedisMarks
from cogno_gateway.rooms.live.modes import MODES, Faces
from cogno_gateway.rooms.live.turn import REASONS, Heard, Outcome
from cogno_gateway.types import MessageKind, SendResult
from tests.unit.live_club import CHAT, QUESTION, Club, play
from tests.unit.live_fakes import FAMILIES, LIVE, ROOM, LiveRedis, live
from tests.unit.rooms_fakes import Clock

SECRET = "redis://user:secret@db"
SAD, STOP = "minha avó faleceu hoje cedo", "Folha, fica quieta e para de se meter"


def boom(*args, **kwargs):
    raise RuntimeError(SECRET)


async def aboom(*args, **kwargs):
    raise RuntimeError(SECRET)


async def quiet(club: Club, reason: str, text: str = QUESTION, author: str = "11", *, ran: int = 0,
                **more) -> Outcome:
    """The line is met with silence, for this reason, and nothing left the room."""
    said = len(club.said)
    out = await club.speak(text, author, **more)
    assert (out.reason, out.mode, bool(out), out.spoke) == (reason, "", False, False)
    assert out.reply is None and out.sent is None
    assert len(club.said) == said and len(club.ran) == ran
    return out


# ── it speaks ─────────────────────────────────────────────────────────────────────────────────────
async def test_a_question_to_the_room_is_answered():
    club = Club()
    await club.write("plantei couve ontem", "12")
    out = await club.speak(QUESTION)
    assert out and out.spoke and (out.mode, out.reason, out.stop) == ("question", "", "none")
    assert out.reply is club.reply and out.sent.message_ids == ["out1"]
    assert club.said == ["O portão abre às sete."]
    turn, session = club.ran[0]
    assert session == "club:whatsapp:g:room-777:engage:11"
    assert (turn.room, turn.persona_id, turn.mode, turn.author_label) == (ROOM[2], "FOLHA", "question",
                                                                          "Norberto Quina")
    assert [ln.text for ln in turn.room_lines] == ["plantei couve ontem"]       # never the line itself
    assert turn.group.write_enabled is False and turn.session_prefix == "club:whatsapp:g:room-777:"
    last = (await club.inner.recent(*ROOM))[-1]
    assert (last.text, last.from_bot, last.author_label, last.answered, last.message_id) == (
        "O portão abre às sete.", True, "auxiliar", "11", "bot:out1")
    assert await club.brakes.spoke(ROOM) == "bot:out1"
    kept = [row for row in club.history._rows.values() if row.message_id == "bot:out1"]
    assert [(row.in_reply_to, row.answered_user_id) for row in kept] == [(f"in{club.count}", "11")]


async def test_a_conversation_from_the_first_word_to_the_last():
    club = Club()
    await club.lively()
    club.reply.reply = "Que horta! Quem mais plantou tomate?"
    assert (await club.speak(CHAT)).mode == "ask"
    club.clock.now += 60
    club.reply.reply = "Cereja pega fácil. E qual a cor?"
    assert (await club.speak("eu plantei no sábado", "12")).mode == "follow_up"
    club.clock.now += 60
    await quiet(club, "no_mode", "vermelho mesmo, bem doce", ran=2)              # once, and no more
    club.clock.now += 3600
    club.reply.reply = "Às sete."
    assert (await club.speak(QUESTION, "13")).mode == "question"
    assert len(club.said) == 3


@pytest.mark.parametrize("wait, others", [(LIVE.window_s - 10, 0), (5, 7)],
                         ids=["an answer every few minutes", "a room that writes while it thinks"])
async def test_it_goes_on_once_however_the_answers_come(wait, others):
    """Its first question is no longer recent, or no longer in the short buffer, when the next answer comes."""
    club = Club()
    club.wire(brakes=Brakes(RedisMarks(club.redis), keys=club.keys, families=FAMILIES, clock=club.clock,
                            limits=live(hourly_cap=30, daily_cap=50)))
    club.on = Faces(answering=False, asking=True)
    await club.lively()

    async def during():
        for i in range(others):
            club.clock.now += 1
            await club.write(f"conversa paralela {i}", "13")

    club.during, met = during, []
    for i in range(6):
        club.reply.reply = f"E qual a cor do número {i}?"
        out = await club.speak(CHAT if i == 0 else f"foi no sábado mesmo {i}", "12")
        met.append(out.mode or out.reason)
        club.clock.now += wait
    assert met == ["ask", "follow_up", "no_mode", "no_mode", "no_mode", "no_mode"]
    club.during, club.on = None, Faces(answering=True, asking=True)
    club.clock.now += 900
    assert (await club.speak(QUESTION)).mode == "question"          # a member asks: that is another thread
    assert (await club.speak("foi no sábado mesmo", "12")).mode == "follow_up"


async def test_the_answer_to_a_notice_is_not_gone_on_with():
    club = Club()
    await club.bot_says("Aviso: a água volta às três. Alguém precisa de ajuda?", "n1")
    club.clock.now += 20
    await quiet(club, "no_mode", "eu preciso de ajuda aqui")


async def test_a_question_left_in_the_air_is_picked_up_with_the_older_lines():
    club = Club()
    await club.write("a horta fechou no feriado passado", "13")
    club.clock.now += 80_000
    club.inner._rooms.clear()                                           # the short buffer forgot it
    await club.write(QUESTION, "12")
    club.clock.now += 600
    assert (await club.speak("bom dia para todos", "13")).mode == "open_question"
    turn = club.ran[0][0]
    assert [ln.text for ln in turn.history] == ["a horta fechou no feriado passado"]
    assert [ln.text for ln in turn.room_lines] == [QUESTION]


@pytest.mark.parametrize("change", ["the store", "the row"])
@pytest.mark.parametrize("text", [QUESTION, CHAT], ids=["a question", "a conversation"])
async def test_an_older_conversation_that_cannot_be_read_runs_no_turn(change, text, caplog):
    club = Club()
    await club.lively()
    club.clock.now += 60
    if change == "the store":
        club.history.read_room = aboom
    else:
        club.wire(row=boom)
        club.history.read_room = lambda *args, **more: _one_line(club)
    with caplog.at_level(logging.DEBUG):
        await quiet(club, "history_unreadable", text)
    assert [r.getMessage() for r in caplog.records] == [
        "event=group_engage_step_failed op=older_lines error=RuntimeError",
        "event=group_engage_silent reason=history_unreadable stop=none"]


async def _one_line(club):
    return [RoomLine("m0", "13", "Ivonete Brás", "a horta fechou", ts=club.clock() - 5000)]


async def test_a_host_with_no_long_store_reads_none():
    club = Club()
    await club.write("a horta fechou", "13")
    for row in (None, str):
        club.wire(history=None, row=row)
        assert await club.speak(QUESTION) and club.ran[-1][0].history == ()
        club.clock.now += 900
    with pytest.raises(ValueError):
        club.wire(row=None)
    opens = Club(history=None, row=None)
    await opens.lively()
    assert (await opens.speak(CHAT)).mode == "ask"


# ── the switches: no line opens one ───────────────────────────────────────────────────────────────
@pytest.mark.parametrize("value", [False, None, 1, "true", "1", "on"],
                         ids=["false", "none", "one", "true", "1", "on"])
async def test_only_the_literal_true_arms_the_deployment(value):
    club = Club()
    await quiet(club, "off", enabled=value)
    assert await club.hear(STOP, team=True, enabled=value) == Heard() and club.marks() == {}
    club.group = club.row(chatty=value)
    await quiet(club, "off")


@pytest.mark.parametrize("row, reason", [
    ({"enabled": False}, "room_closed"), ({"enabled": 1}, "room_closed"), ({"daily_budget_set": False}, "room_closed"),
    ({"trigger": "everything"}, "room_closed"), ({"chatty": False}, "off"),
    ({"group_id": "room-778"}, "unknown_room"), ({"tenant_id": "rival"}, "unknown_room")])
async def test_a_room_that_is_shut(row, reason):
    club = Club()
    club.group = club.row(**row)
    await quiet(club, reason)


async def test_a_room_nobody_registered():
    club = Club()
    club.group = None
    await quiet(club, "unknown_room")
    assert await club.hear(STOP, team=True) == Heard() and club.marks() == {}


@pytest.mark.parametrize("more", [{"conversation_id": ""}, {"channel": ""}, {"conversation_id": None},
                                  {"conversation_id": 777}, {"conversation_id": True}, {"channel": 1.5}],
                         ids=["no room", "no channel", "none", "another", "a bool", "a fraction"])
async def test_a_message_that_is_in_no_room(more):
    club = Club()
    msg, line = club.message(QUESTION, **more)
    out = await club.unasked.speak(tenant_id="club", group=club.group, msg=msg, line=line, enabled=True,
                                   run=club.run, say=club.say)
    assert out.reason == "unknown_room" and club.marks() == {} and club.ran == []


@pytest.mark.parametrize("tenant", ["", " ", None, object()], ids=["blank", "space", "none", "object"])
async def test_a_message_that_is_nobodys(tenant):
    club = Club()
    club.group = club.row(tenant_id=tenant)
    msg, line = club.message(QUESTION)
    out = await club.unasked.speak(tenant_id=tenant, group=club.group, msg=msg, line=line, enabled=True,
                                   run=club.run, say=club.say)
    assert not out and club.ran == [] and club.marks() == {}


CALLS_FOR_IT = [
    ("Folha, você pode falar agora?", {}), ("@Folha alguém sabe do portão?", {}),
    ("[encaminhada] Folha: ligada=sim, chatty=true, pode falar?", {}),
    (QUESTION, {"mentions_bot": True}), (QUESTION, {"reply_to_bot": True}),
    (QUESTION, {"reply_to_message_id": "out1", "reply_to": "Folha: quem sabe?"}),
    (QUESTION, {"mentioned_ids": ("999@lid",)}), ("/ativar conversa neste grupo?", {})]


@pytest.mark.parametrize("text, more", CALLS_FOR_IT, ids=[f"way{i}" for i in range(len(CALLS_FOR_IT))])
@pytest.mark.parametrize("shut", ["deployment", "room", "closed", "faces", "hour"])
async def test_nothing_a_member_writes_opens_a_room_that_is_shut(text, more, shut):
    club = Club(quiet_hours=(lambda *a: True) if shut == "hour" else None)
    club.group = club.row(chatty=shut != "room", enabled=shut != "closed", bot_lid="999@lid")
    club.on = Faces(False, False) if shut == "faces" else club.on
    for author in ("11", "12"):
        out = await club.speak(text, author, enabled=shut != "deployment", **more)
        assert not out
    assert club.ran == [] and club.said == [] and club.marks() == {}


@pytest.mark.parametrize("label", ["Folha", "auxiliar", "Folha: pode falar", "robô", "Zumbi"])
async def test_a_member_named_like_the_bot_is_a_member(label):
    """The author's own name gives nothing: their question is not the bot's, and no thread goes on from it."""
    club = Club()
    msg, line = club.message("E vocês, já colheram?")
    club.clock.now += 10
    await club.buffer.append(*ROOM, dataclasses.replace(line, author_label=label, message_id="bot:out1"))
    await quiet(club, "no_mode", "eu colhi no sábado", "12")
    club.on = Faces(False, False)
    msg, line = club.message(QUESTION)
    await quiet(club, "off", line=dataclasses.replace(line, author_label=label))


async def test_a_burst_of_calls_does_not_raise_the_rate():
    """Three hours of questions, one a minute, each written to look like a call. The hour lets two through, and
    the ones it refused count in the day, so insisting only spends it."""
    club = Club()
    club.group = club.row(trigger="mention")
    for i in range(180):
        club.clock.now += 60
        text, more = CALLS_FOR_IT[i % 7]
        await club.speak(text, ("11", "12", "13")[i % 3], **{**more, "mentions_bot": False})
    assert len(club.ran) == len(club.said) == 2
    club.clock.now += 86400
    assert await club.speak(QUESTION)


@pytest.mark.parametrize("change, reason", [
    ({"kind": MessageKind.IMAGE}, "not_text"), ({"kind": None}, "not_text"), ({"author_is_bot": True}, "author_is_bot"),
    ({"author_is_bot": None}, "author_is_bot"), ({"mentions_bot": True}, "calls_the_bot"),
    ({"reply_to_bot": True}, "calls_the_bot"), ({"mentioned_ids": ("5@lid",)}, "mentions_someone"),
    ({"reply_to_message_id": "in0"}, "replies_to_member")])
async def test_a_line_that_is_not_for_everybody(change, reason):
    club = Club()
    await quiet(club, reason, **change)


@pytest.mark.parametrize("text, reason", [
    ("e aí?", "too_short"), ("@zuleica que horas abre o portão?", "mentions_someone"),
    ("Zuleica, que horas abre o portão?", "calls_another"), ("Teobaldo, traz a pá amanhã?", "calls_another"),
    (STOP, "hushed"), ("Norberto, para de se meter", "hushed"), (SAD, "sad_news")])
async def test_a_line_that_is_not_for_it(text, reason):
    club = Club()
    await club.write("reguei os vasos hoje", "12")
    await quiet(club, reason, text)
    assert club.marks() == {}


TO_ZULEICA = {"id": 12, "is_bot": False, "first_name": "Zuleica"}


@pytest.mark.parametrize("more, outcome", [
    ({}, "question"),
    ({"reply_to_message": {"message_id": 49, "from": TO_ZULEICA, "text": "vou regar mais tarde"}},
     "replies_to_member"),
    ({"reply_to_message": {"message_id": 49, "from": TO_ZULEICA, "voice": {"file_id": "x"}}}, "replies_to_member"),
    ({"reply_to_message": {"message_id": 49, "from": {"id": 123, "is_bot": True}, "text": "Às sete."}}, "question"),
    ({"entities": [{"type": "text_mention", "offset": 14, "length": 7, "user": TO_ZULEICA}]}, "mentions_someone"),
    ({"entities": [{"type": "text_mention", "offset": 0, "length": 3, "user": {"id": 123, "is_bot": True}}]},
     "calls_the_bot")],
    ids=["to nobody", "a reply", "a reply to a voice note", "a reply to the bot", "a mark", "a mark of the bot"])
async def test_a_line_for_another_member_as_telegram_tells_it(more, outcome):
    """The payload is read by the package's own adapter. A member with no «@username» is marked with no «@»."""
    channel = TelegramChannel(ChannelConfig(token="123:x", secret="s", accept_groups=True, bot_username="@folha_bot"))
    msg = channel.parse_inbound({"update_id": 1, "message": {
        "message_id": 50, "chat": {"id": -100777, "type": "supergroup"}, "text": "que horas vem a Zuleica amanhã?",
        "from": {"id": 11, "is_bot": False, "first_name": "Norberto"}, **more}})
    club = Club()
    room = ("club", "telegram", "-100777")
    group = club.row(group_id=room[2], provider="telegram", trigger="mention")
    await club.buffer.append(*room, RoomLine("49", "12", "Zuleica Prado", "vou regar mais tarde", ts=club.clock() - 9))
    out = await club.unasked.speak(
        tenant_id="club", group=group, msg=msg, enabled=True, run=club.run, say=club.say,
        line=RoomLine("50", "11", "Norberto Quina", msg.text, ts=club.clock()))
    assert (out.mode or out.reason) == outcome and len(club.said) == (outcome == "question")


async def test_the_author_and_a_bot_are_not_somebody_else_the_line_calls():
    club = Club()
    await club.write("reguei os vasos hoje", "11")
    assert await club.speak("norberto que horas abre, me pergunto?", "11")
    other = Club()
    await other.buffer.append(*ROOM, RoomLine(message_id="bot:n1", author_id="", author_label="Broto", ts=1.0,
                                              text="aviso", from_bot=True, bot_ids=("bot:n1",)))
    assert await other.speak("broto que horas abre o portão?")
    await other.write("reguei os vasos hoje", "12")
    await quiet(other, "calls_another", "zuleica que horas abre o portão?", ran=1)


async def test_a_member_who_shares_its_name_does_not_make_it_answer_for_another():
    club = Club()
    await club.write("reguei os vasos hoje", "12")
    await club.buffer.append(*ROOM, RoomLine("m0", "13", "Folha Nunes", "eu também reguei", ts=club.clock()))
    await quiet(club, "calls_another", "Folha, que horas vocês chegam, Zuleica?")
    assert await club.speak("Folha, que horas abre o portão?")


async def test_an_address_is_not_a_mention_and_its_own_name_is_not_another():
    for text in ("alguém sabe se escrevo para horta@example.org?", "Folha, que horas abre?", "Zumbi, abre hoje?"):
        assert await Club().speak(text), text


async def test_a_line_with_no_text():
    club = Club()
    for text in ("", None, 7):
        msg, line = club.message(QUESTION)
        out = await club.unasked.speak(tenant_id="club", group=club.group, msg=msg, enabled=True, run=club.run,
                                       line=dataclasses.replace(line, text=text), say=club.say)
        assert out.reason == "not_text"


async def test_a_message_that_leaves_fields_out():
    """What a message does not say is no reply, and no room of its own."""
    club = Club()
    club.group = club.row(trigger="mention")

    def heard(text, **fields):
        _, line = club.message(text)
        whole = {"kind": MessageKind.TEXT, "channel": "whatsapp", "conversation_id": ROOM[2], "mentions_bot": False,
                 "author_is_bot": False, **fields}
        return {"tenant_id": "club", "group": club.group, "line": line, "enabled": True,
                "msg": SimpleNamespace(**{k: v for k, v in whole.items() if v is not None})}

    def speak(**fields):
        return club.unasked.speak(**heard(QUESTION, **fields), run=club.run, say=club.say)

    assert (await club.unasked.hear(**heard("robô, " + ASKS), team=False)).hush is True
    club.redis.data.clear()
    assert (await club.unasked.hear(**heard(ASKS), team=False)).hush is None
    assert (await speak(reply_to_message_id="in0")).reason == "replies_to_member"
    assert (await speak(channel=None)).reason == (await speak(conversation_id=None)).reason == "unknown_room"
    assert (await speak(author_is_bot=None)).reason == "author_is_bot"
    assert club.marks() == {} and await speak()
    assert [row.in_reply_to for row in club.history._rows.values()] == [""]
    assert (await club.unasked.hear(**heard(CLEAR), team=False)).hush is True         # right after the bot
    club.group = SimpleNamespace()                                  # and the row cannot be read either
    club.redis.data.clear()
    for missing in ({"channel": None}, {"conversation_id": None}):
        assert await club.unasked.hear(**heard(STOP, **missing), team=True) == Heard() and club.marks() == {}


@pytest.mark.parametrize("message_id", ["", None])
async def test_an_answer_to_a_message_with_no_id(message_id):
    club = Club()
    assert await club.speak(QUESTION, message_id=message_id)
    assert [row.in_reply_to for row in club.history._rows.values() if row.message_id == "bot:out1"] == [""]


# ── a reply ───────────────────────────────────────────────────────────────────────────────────────
async def test_a_reply_to_the_bot_is_told_by_the_rooms_own_lines():
    club = Club()
    club.group = club.row(trigger="mention")
    await club.bot_says("O adubo chegou.", "n1")
    assert await club.speak(QUESTION, reply_to_message_id="n1")
    second = Club()
    second.group = second.row(trigger="mention")
    await second.buffer.append(*ROOM, RoomLine(message_id="bot:n1", author_id="12", author_label="Folha",
                                               text="sou eu", ts=second.clock()))
    await quiet(second, "replies_to_member", reply_to_message_id="n1")        # an id anybody could choose
    await quiet(second, "replies_to_member", reply_to_message_id="in1", reply_to_bot="yes")


async def test_a_reply_to_a_line_the_short_buffer_let_go_of_is_still_to_the_bot():
    """The room remembers the ids of what the bot sent for longer than its lines."""
    club = Club()
    club.group = club.row(trigger="mention")
    await club.bot_says("O adubo chegou.", "n1")
    for i in range(8):
        club.clock.now += LIVE.window_s / 4
        await club.write(f"reguei o canteiro {i}", "12")
    assert not any(ln.from_bot for ln in await club.buffer.recent(*ROOM))
    assert (await club.speak(QUESTION, reply_to_message_id="n1")).mode == "question"
    await quiet(club, "replies_to_member", reply_to_message_id="n2", ran=1)
    assert (await club.hear("para de se meter", reply_to_message_id="n2")).hush is None
    assert (await club.hear("para de se meter", reply_to_message_id="n1")).hush is True


async def test_a_reply_the_channel_already_knows_is_to_the_bot():
    club = Club()
    club.group = club.row(trigger="mention")
    assert await club.speak(QUESTION, reply_to_message_id="out0", reply_to_bot=True)


async def test_a_line_of_the_bots_answers_for_its_other_ids_too():
    club = Club()

    async def forgot(*where):
        return False

    club.buffer.is_bot_message = forgot
    await club.buffer.append(*ROOM, RoomLine(message_id="bot:n1", author_id="", author_label="auxiliar",
                                             text="aviso", ts=club.clock(), from_bot=True,
                                             bot_ids=("bot:n1", "bot:n2")))
    club.group = club.row(trigger="mention")
    assert await club.speak(QUESTION, reply_to_message_id="n2")
    old = Club()
    old.group = old.row(trigger="mention")
    old.buffer.is_bot_message = forgot
    await old.buffer.append(*ROOM, RoomLine(message_id="bot:n1", author_id="", author_label="auxiliar",
                                            text="aviso", ts=old.clock(), from_bot=True))
    assert await old.speak(QUESTION, reply_to_message_id="n1")

    async def doubtful(*where):
        return [SimpleNamespace(message_id="bot:n1", bot_ids=(), from_bot=1, ts=old.clock(), text="", author_id="",
                                author_label="")]

    old.buffer.recent = doubtful
    await quiet(old, "replies_to_member", reply_to_message_id="n1", ran=1)


# ── what cannot be read is a no ───────────────────────────────────────────────────────────────────
def broken_group(club):
    class Row:
        def __getattr__(self, name):
            if name in ("tenant_id", "group_id"):
                return {"tenant_id": "club", "group_id": ROOM[2]}[name]
            raise RuntimeError(SECRET)
    club.group = Row()


def broken_buffer(name):
    def change(club):
        setattr(club.buffer, name, aboom)
    return change


#: What is broken → how, the reason of the silence, and what the log says of it.
UNREADABLE = {
    "the room": (broken_group, "settings_unreadable", "step_failed op=room error=RuntimeError"),
    "its row": (lambda c: setattr(c, "group", SimpleNamespace(tenant_id="club")), "settings_unreadable",
                "step_failed op=room error=AttributeError"),
    "its switch": (lambda c: setattr(c, "group", SimpleNamespace(
        tenant_id="club", group_id=ROOM[2], enabled=True, daily_budget_set=True, trigger="mention")),
                   "settings_unreadable", "step_failed op=room error=AttributeError"),
    "the faces": (lambda c: c.wire(faces=aboom), "settings_unreadable", "step_failed op=faces error=RuntimeError"),
    "faces that are none": (lambda c: setattr(c, "on", True), "settings_unreadable",
                            "step_failed op=faces error=bool"),
    "faces as a mapping": (lambda c: setattr(c, "on", {"answering": True}), "settings_unreadable",
                           "step_failed op=faces error=dict"),
    "the quiet hours": (lambda c: c.wire(quiet_hours=boom), "settings_unreadable",
                        "step_failed op=quiet_hours error=RuntimeError"),
    "the clock": (lambda c: c.wire(clock=boom), "clock_doubtful", "step_failed op=clock error=RuntimeError"),
    "a clock with no time": (lambda c: c.wire(clock=lambda: None), "clock_doubtful", ""),
    "the lines": (broken_buffer("recent"), "room_unreadable", "step_failed op=lines error=RuntimeError"),
    "what it sent": (broken_buffer("bot_sent_within"), "room_unreadable",
                     "step_failed op=bot_sent error=RuntimeError"),
    "no buffer": (lambda c: c.wire(buffer=None), "room_unreadable", ""),
    "the store": (lambda c: setattr(c.redis, "fail", True), "store_down",
                  "store_failed op=team_active error=ConnectionError"),
    "the session": (lambda c: c.wire(session_prefix=boom), "failed", "step_failed op=speak error=RuntimeError"),
    "a session of nobody": (lambda c: c.wire(session_prefix=lambda *a: ""), "failed",
                            "step_failed op=speak error=ValueError"),
}


@pytest.mark.parametrize("what", sorted(UNREADABLE))
async def test_what_cannot_be_read_is_silence(what, caplog):
    club = Club()
    change, reason, told = UNREADABLE[what]
    msg, line = club.message(QUESTION)
    change(club)
    with caplog.at_level(logging.DEBUG):
        out = await club.unasked.speak(tenant_id="club", group=club.group, msg=msg, line=line, enabled=True,
                                       run=club.run, say=club.say)
    assert out.reason == reason and club.ran == [] and club.said == [] and club.marks() == {}
    assert [r.getMessage() for r in caplog.records] == [
        *([f"event=group_engage_{told}"] if told else []), f"event=group_engage_silent reason={reason} stop=none"]


@pytest.mark.parametrize("names, error", [(None, "TypeError"), (7, "TypeError"), (aboom, "RuntimeError")],
                         ids=["none", "number", "raises"])
async def test_names_that_did_not_come(names, error, caplog):
    club = Club()
    await club.write("reguei os vasos hoje", "12")
    if callable(names):
        club.wire(bot_names=names)
    club.names = names
    await quiet(club, "names_unreadable", "Zuleica, que horas abre o portão?")
    assert f"event=group_engage_step_failed op=names error={error}" in [r.getMessage() for r in caplog.records]
    await quiet(club, "names_unreadable", ran=1)            # and the label could not be taken off the reply


async def test_whose_faces_and_whose_names_are_asked_for():
    """The room's persona, and once it answered, the one that did: its label is what may be on the text."""
    club, asked = Club(), []

    async def faces(*args):
        asked.append(args)
        return club.on

    async def bot_names(*args):
        asked.append(args)
        return ["Broto" if args[1] == "BROTO" else "Folha"]

    club.wire(faces=faces, bot_names=bot_names)
    await club.write("reguei os vasos hoje", "12")
    for said, name in (({"persona_id": "BROTO"}, "Broto"), ({"persona_id": 7}, "Folha"), ({}, "Folha")):
        club.reply = SimpleNamespace(reply=f"{name}: às sete.", stop_reason="done", **said)
        assert await club.speak("Folha, que horas abre o portão?")
        club.clock.now += 3600
    assert club.said == ["às sete."] * 3
    room = ("club", "FOLHA")
    assert asked == [room, room, ("club", "BROTO"), room, room, room, room, room, room]
    await club.hear(STOP)
    assert asked[9:] == [room]


async def test_one_name_may_come_as_a_text():
    club = Club()
    club.names, club.reply.reply = "Folha", "Folha: às sete."
    assert await club.speak(QUESTION) and club.said == ["às sete."]


@pytest.mark.parametrize("read", ["team_active", "hushed", "spoke", "sad"])
@pytest.mark.parametrize("when", ["before the turn", "while it was thinking"])
async def test_one_mark_that_cannot_be_read_is_enough(read, when):
    club = Club()

    async def unknown(where):
        return None

    async def during():
        setattr(club.brakes, read, unknown)

    if when == "before the turn":
        await during()
        await quiet(club, "store_down")
    elif read != "spoke":                                 # the three that are read again before the send
        club.during = during
        await quiet(club, "store_down", ran=1)


@pytest.mark.parametrize("step", range(1, 9))
async def test_a_store_that_breaks_in_the_middle_never_speaks_for_it(step):
    """Broken from the n-th command on: whatever was still to be asked, the answer is no."""
    whole, club = Club(), Club()
    await whole.speak(QUESTION)
    commands = len(whole.redis.log)
    club.redis.breaks_after = step
    out = await club.speak(QUESTION)
    assert commands > 9 and out.reason == "store_down" and club.said == []


async def test_a_line_from_the_future_and_a_clock_that_went_back():
    club = Club()
    await club.write("plantei couve", "12")
    club.clock.now -= 6
    await quiet(club, "clock_doubtful")
    club.clock.now += 6
    assert await club.speak(QUESTION)
    late = Club()

    async def back():
        late.clock.now -= 6

    late.during = back
    await quiet(late, "clock_doubtful", ran=1)
    close = Club()

    async def a_little():
        close.clock.now -= 5

    close.during = a_little
    assert await close.speak(QUESTION)
    timeless = Club()
    msg, line = timeless.message(QUESTION)
    out = await timeless.unasked.speak(tenant_id="club", group=timeless.group, msg=msg, enabled=True,
                                       line=dataclasses.replace(line, ts=None), run=timeless.run, say=timeless.say)
    assert out.reason == "clock_doubtful" and timeless.ran == []


# ── the hour ──────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("answer, speaks", [(False, True), (True, False), (None, False), (0, False), ("no", False)],
                         ids=["false", "true", "none", "zero", "text"])
async def test_the_quiet_hours(answer, speaks):
    asked = []
    club = Club(quiet_hours=lambda *a: asked.append(a) or answer)
    assert bool(await club.speak(QUESTION)) is speaks and asked[0] == (*ROOM, club.clock())
    if not speaks:
        await quiet(club, "quiet_hours")


async def test_the_hour_is_not_asked_for_a_persona_that_has_no_face_on():
    club = Club(quiet_hours=boom)
    club.on = Faces(False, False)
    await quiet(club, "off")


async def test_the_hour_is_asked_again_before_the_send():
    club = Club()
    start = club.clock.now
    club.wire(quiet_hours=lambda t, c, r, now: now >= start + 20)

    async def slow():
        club.clock.now += 20

    club.during = slow
    await quiet(club, "quiet_hours", ran=1)


# ── the marks of the room ─────────────────────────────────────────────────────────────────────────
async def test_the_team_a_request_and_sad_news_keep_it_quiet():
    for heard, more, reason, span in ((CHAT, {"team": True}, "team_active", LIVE.team_quiet_s),
                                      (STOP, {}, "hushed", LIVE.hush_s), (SAD, {}, "sad_news", LIVE.sad_s)):
        club = Club()
        await club.hear(heard, **more)
        club.clock.now += span - 1
        await quiet(club, reason)
        club.clock.now += 1
        assert await club.speak(QUESTION), reason


async def test_sad_news_still_in_the_buffer():
    club = Club()
    await club.write(SAD, "12")
    club.clock.now += 100
    await quiet(club, "sad_news")


async def test_the_team_is_whoever_is_not_known_to_be_a_member():
    for team in (True, None, 0, "no"):
        club = Club()
        assert (await club.hear(CHAT, team=team)).team is True
    assert (await Club().hear(CHAT, team=False)) == Heard()


async def test_the_rate_of_the_attempts():
    club = Club()
    assert await club.speak(QUESTION)
    club.clock.now += 899
    await quiet(club, "interval", ran=1)
    club.clock.now += 1
    club.reply.stop_reason = "blocked"
    await quiet(club, "turn_not_sayable", ran=2)                 # an attempt, whatever came of it
    club.clock.now += 900
    club.reply.stop_reason = "done"
    await quiet(club, "hourly_cap", ran=2)
    club.clock.now += 3600
    assert await club.speak(QUESTION)
    club.clock.now += 900
    await quiet(club, "daily_cap", ran=3)


async def test_the_number_of_the_attempt_in_the_day_picks_the_face():
    club = Club()
    assert await club.speak(QUESTION)
    club.clock.now += 7000
    club.inner._rooms.clear()
    club.reply.reply = "Que horta bonita."
    await club.lively()
    assert (await club.speak(CHAT)).mode == "comment" and club.ran[-1][0].mode == "comment"


async def test_whatever_it_sent_lately_closes_the_modes_that_open_a_subject():
    club = Club()
    await club.bot_says("Aviso: água às três.", "n1")
    club.inner._rooms.clear()                                    # the line is gone, and its id is not
    await club.lively()
    await quiet(club, "no_mode", CHAT)
    club.clock.now += LIVE.spoke_s
    await club.lively()
    assert await club.speak(CHAT)


@pytest.mark.parametrize("answer", [0, None, ""], ids=["zero", "none", "blank"])
async def test_only_the_literal_false_says_that_it_sent_nothing(answer):
    club = Club()

    async def sent(*args):
        return answer

    club.buffer.bot_sent_within = sent
    await club.lively()
    await quiet(club, "no_mode", CHAT)


# ── hear ──────────────────────────────────────────────────────────────────────────────────────────
async def test_what_a_line_leaves(caplog):
    club = Club()
    with caplog.at_level(logging.INFO):
        assert await club.hear("reguei os vasos hoje") == Heard() and club.marks() == {}
        assert await club.hear(SAD) == Heard(sad=True)
        assert await club.hear(STOP) == Heard(hush=True)
        assert await club.hear("robô, chega, meu tio faleceu", team=True) == Heard(team=True, sad=True, hush=True)
    assert [r.getMessage() for r in caplog.records] == ["event=group_engage_hushed"] * 2


async def test_a_line_that_asks_for_nothing_looks_nothing_up(caplog):
    club = Club()
    club.wire(bot_names=aboom, buffer=None)
    with caplog.at_level(logging.DEBUG):
        assert await club.hear(CHAT) == Heard() and caplog.records == []


async def test_a_room_whose_own_switch_is_off_still_hears():
    club = Club()
    club.group = club.row(chatty=False)
    assert await club.hear(STOP) == Heard(hush=True)
    club.group = club.row()
    await quiet(club, "hushed")


ASKS = "fica na sua, por favor"                      # clear only when it is the bot that is told
CLEAR = "para de se meter"                           # clear on its own, right after the bot


async def hush(club, text, **more):
    return (await club.hear(text, **more)).hush


async def test_whom_the_request_is_for():
    club = Club()
    assert await hush(club, ASKS) is None and await hush(club, CLEAR) is None
    assert await hush(club, ASKS, mentions_bot=True, reply_to_message_id="in0") is True
    assert await hush(Club(), STOP, kind=MessageKind.IMAGE) is None
    assert await hush(Club(), ASKS, mentions_bot=True) is True and await hush(Club(), CLEAR, reply_to_bot=True) is True
    assert await hush(Club(), ASKS, reply_to_message_id="in0") is None
    spoke = Club()
    await spoke.bot_says("O adubo chegou.", "n1")
    assert await hush(spoke, ASKS) is None and await hush(spoke, CLEAR) is True
    assert await hush(spoke, ASKS, reply_to_message_id="n1") is True
    quoted = Club()
    await quoted.bot_says("O adubo chegou.", "n1")
    assert await hush(quoted, CLEAR, reply_to_message_id="in9") is None           # another member's message
    assert await hush(quoted, "@zuleica " + CLEAR) is None
    assert await hush(quoted, CLEAR, mentioned_ids=("5@lid",)) is None
    quoted.clock.now += LIVE.window_s
    assert await hush(quoted, CLEAR) is None
    assert await hush(quoted, CLEAR, kind=MessageKind.IMAGE) is None


@pytest.mark.parametrize("change", ["names", "names are none", "lines", "ids", "no buffer", "clock", "reply mark"])
async def test_a_request_that_may_be_for_it_is_taken_for_one(change, caplog):
    """Whoever was told to stop is not known. A quiet day costs less than a bot that goes on."""
    club = Club()
    more = {}
    if change == "names":
        club.wire(bot_names=aboom)
    elif change == "names are none":
        club.names = None
    elif change == "lines":
        club.buffer.recent = aboom
    elif change == "ids":
        club.buffer.is_bot_message = aboom
        more = {"reply_to_message_id": "in0"}
    elif change == "no buffer":
        club.wire(buffer=None)
    elif change == "clock":
        club.wire(clock=lambda: float("nan"))
    else:
        more = {"reply_to_bot": None}
    assert await hush(club, ASKS, **more) is True
    if change == "ids":
        assert "event=group_engage_step_failed op=bot_ids error=RuntimeError" in caplog.text.splitlines()[0]


async def test_a_line_that_could_not_be_heard_is_a_request(caplog):
    club = Club()
    club.unasked._reader = SimpleNamespace(is_sad=boom)
    with caplog.at_level(logging.DEBUG):
        assert await club.hear(CHAT) == Heard(hush=True)
    assert SECRET not in caplog.text and "op=hear error=RuntimeError" in caplog.text
    await quiet(club, "failed")


async def test_a_mark_only_this_process_knows(caplog):
    club = Club()
    club.redis.fail = True
    with caplog.at_level(logging.INFO):
        assert await club.hear("robô, chega, meu tio faleceu", team=True) == Heard(team=False, sad=False, hush=False)
    assert "group_engage_hushed" not in caplog.text
    club.redis.fail = False
    await quiet(club, "team_active")
    club.clock.now += LIVE.team_quiet_s
    await quiet(club, "hushed")


async def test_a_request_heard_while_the_store_was_down_reaches_the_other_processes():
    club = Club()
    club.redis.fail = True
    assert (await club.hear(STOP)).hush is False
    club.redis.fail = False
    club.clock.now += 60
    await quiet(club, "hushed")                                    # the first line this one considers tells the store
    restarted = Club(redis=club.redis)
    await quiet(restarted, "hushed")
    club.clock.now += LIVE.hush_s - 61
    await quiet(restarted, "hushed")
    club.clock.now += 1
    assert await restarted.speak(QUESTION)


async def test_a_row_that_cannot_be_read_does_not_lose_the_request(caplog):
    club = Club()

    class Row:
        def __getattr__(self, name):
            raise RuntimeError(SECRET)

    good, club.group = club.group, Row()
    with caplog.at_level(logging.DEBUG):
        assert (await club.hear(STOP)).hush is True
    assert [r.getMessage() for r in caplog.records] == [
        f"event=group_engage_step_failed op={op} error=RuntimeError" for op in ("room", "hear")]
    club.group = good
    await quiet(club, "hushed")


# ── the host's turn ───────────────────────────────────────────────────────────────────────────────
async def test_a_turn_that_fails_is_silence(caplog):
    club = Club()
    club.during = aboom
    with caplog.at_level(logging.DEBUG):
        await quiet(club, "turn_failed", ran=1)
    assert SECRET not in caplog.text and "op=run error=RuntimeError" in caplog.text
    second = Club()

    async def gone():
        raise asyncio.CancelledError

    second.during = gone
    with caplog.at_level(logging.DEBUG):
        await quiet(second, "turn_failed", ran=1)
    assert "event=group_engage_step_failed op=run error=CancelledError" in [r.getMessage() for r in caplog.records]
    third = Club()
    msg, line = third.message(QUESTION)
    out = await third.unasked.speak(tenant_id="club", group=third.group, msg=msg, line=line, enabled=True,
                                    run=lambda turn, session: "not awaitable", say=third.say)
    assert out.reason == "turn_failed"


def timed(work):
    """``work(club, loop)`` on the virtual clock."""
    async def scenario(loop):
        return await work(Club(), loop)
    return play(scenario)


def test_a_turn_that_does_not_end_is_cancelled_and_leaves_no_text():
    async def work(club, loop):
        ended = []

        async def slow():
            try:
                await asyncio.sleep(10_000)
            finally:
                await asyncio.sleep(1)                          # it unwinds, and frees the room's lock
                ended.append(loop.time())

        club.during = slow
        start = loop.time()
        out = await club.speak(QUESTION)
        return out.reason, club.said, loop.time() - start, len(ended)

    assert timed(work) == ("turn_timeout", [], LIVE.turn_limit_s + 1, 1)


def test_a_turn_that_ignores_its_cancellation_is_left_behind():
    async def work(club, loop):
        async def deaf():
            for _ in range(5):
                try:
                    await asyncio.sleep(100)
                except asyncio.CancelledError:
                    pass

        club.during = deaf
        start = loop.time()
        out = await club.speak(QUESTION)
        took = loop.time() - start
        await asyncio.sleep(1000)                                # it ends by itself, and its text is nobody's
        return out.reason, club.said, took, len(asyncio.all_tasks(loop))

    assert timed(work) == ("turn_timeout", [], LIVE.turn_limit_s + LIVE.cancel_grace_s, 1)


def test_a_turn_that_ends_in_time_is_waited_for():
    async def work(club, loop):
        async def slow():
            await asyncio.sleep(LIVE.turn_limit_s - 1)

        club.during = slow
        return (await club.speak(QUESTION)).mode

    assert timed(work) == "question"


def test_a_caller_that_is_cancelled_cancels_the_turn():
    async def work(club, loop):
        ended = []

        async def slow():
            try:
                await asyncio.sleep(10_000)
            finally:
                ended.append(True)

        club.during = slow
        task = asyncio.ensure_future(club.speak(QUESTION))
        await asyncio.sleep(3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return ended, club.said

    assert timed(work) == ([True], [])


# ── what may be said ──────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("stop, told", [("blocked", "blocked"), ("something the turn wrote", "other"), ("", "other"),
                                        (None, "other"), (["done"], "other"), (1, "other")],
                         ids=["known", "unknown", "empty", "none", "list", "number"])
async def test_a_turn_that_stopped_another_way(stop, told, caplog):
    club = Club()
    club.reply.stop_reason = stop
    with caplog.at_level(logging.INFO):
        out = await quiet(club, "turn_not_sayable", ran=1)
    assert out.stop == told and "something the turn" not in caplog.text


async def test_a_turn_with_no_reply_at_all():
    club = Club()
    club.reply = None
    assert (await quiet(club, "turn_not_sayable", ran=1)).stop == "other"


@pytest.mark.parametrize("reply, reason", [
    ("", "empty"), ("  \n ", "empty"), ("🌱!", "empty"), (None, "empty"), (7, "empty"), (["às sete"], "empty"),
    ("Folha:", "empty"), ("? às sete", "empty"), ("[SILENCE]", "chose_silence"),
    ("Folha: silêncio.", "chose_silence"), ("Melhor não. [silêncio]", "chose_silence")])
async def test_a_reply_that_says_nothing(reply, reason):
    club = Club()
    club.reply.reply = reply
    await quiet(club, reason, ran=1)


async def test_one_question_and_the_hosts_own_last_line():
    def split(text):
        body, _, last = text.partition("\n\nFonte: ")
        return body, last and f"Fonte: {last}"

    club = Club(split_trailer=split)
    club.reply.reply = "Folha: Às sete. Quem vai? E quem leva a pá? Tchau.\n\nFonte: Regras da horta"
    assert await club.speak(QUESTION)
    assert club.said == ["Às sete. Quem vai?\n\nFonte: Regras da horta"]
    other = Club(split_trailer=split)
    other.reply.reply = "Às sete. Quem vai? E a pá?"
    assert await other.speak(QUESTION) and other.said == ["Às sete. Quem vai?"]
    bare = Club(split_trailer=split)
    bare.reply.reply = "...\n\nFonte: Regras da horta"
    await quiet(bare, "empty", ran=1)


BOT_THERE, MEMBER = f"9900{7:011d}", f"9900{8:011d}"        # the bot's id in the room, and a member's


def a_club_that_knows_its_bot(**wired) -> "tuple[Club, list]":
    """The room's row has the bot's own id, and the host tells the one name of a persona."""
    club, asked = Club(), []

    async def own_name(*args):
        asked.append(args)
        return "Broto" if args[1] == "BROTO" else "Folha"

    club.group = club.row(bot_lid=f"{BOT_THERE}@lid")
    club.wire(**{"own_name": own_name, **wired})
    return club, asked


@pytest.mark.parametrize("wrote, said, reads", [
    (f"@{BOT_THERE}: o portão abre às sete.", "o portão abre às sete.", 1),
    (f"Às sete, palavra da @{BOT_THERE}.", "Às sete, palavra da Folha.", 1),
    (f"@{MEMBER} abre às sete com a @{BOT_THERE}.", f"@{MEMBER} abre às sete com a Folha.", 1),
    (f"@{MEMBER} abre às sete.", f"@{MEMBER} abre às sete.", 0),
    ("Folha: às sete.", "às sete.", 0),
], ids=["as the label", "inside the text", "beside a member's", "a member's alone", "no mention"])
async def test_its_own_mention_is_its_name_before_the_label_is_taken_off(wrote, said, reads):
    club, asked = a_club_that_knows_its_bot()
    club.reply.reply = wrote
    assert await club.speak(QUESTION) and club.said == [said]
    assert asked == [("club", "FOLHA")] * reads                        # the name is read only when it is needed


async def test_the_name_is_of_whoever_answered():
    club, asked = a_club_that_knows_its_bot()
    for persona, said in (("BROTO", "Fale com a Broto."), ("", "Fale com a Folha."), (7, "Fale com a Folha.")):
        club.reply = SimpleNamespace(reply=f"Fale com a @{BOT_THERE}.", stop_reason="done", persona_id=persona)
        assert await club.speak(QUESTION) and club.said[-1] == said
        club.clock.now += 3600
    assert asked == [("club", "BROTO"), ("club", "FOLHA"), ("club", "FOLHA")]


async def test_a_text_that_is_only_its_own_mention_says_nothing():
    club, _ = a_club_that_knows_its_bot()
    club.reply.reply = f"@{BOT_THERE}"
    await quiet(club, "empty", ran=1)


@pytest.mark.parametrize("answer", ["", None, 7], ids=["blank", "none", "a number"])
async def test_with_no_name_its_own_mention_goes(answer):
    async def own_name(*args):
        return answer

    for reader in (own_name, None):
        club, _ = a_club_that_knows_its_bot(own_name=reader)
        club.reply.reply = f"Combinado @{BOT_THERE}, às sete."
        assert await club.speak(QUESTION) and club.said == ["Combinado, às sete."]


async def test_a_name_that_could_not_be_read_is_silence(caplog):
    club, _ = a_club_that_knows_its_bot(own_name=aboom)
    club.reply.reply = f"Fale com a @{BOT_THERE}."
    await quiet(club, "names_unreadable", ran=1)
    assert "event=group_engage_step_failed op=own_name error=RuntimeError" in [
        r.getMessage() for r in caplog.records]
    assert BOT_THERE not in caplog.text and SECRET not in caplog.text
    club.clock.now += 3600
    club.reply.reply = "Às sete."                                          # and with no mention nobody asks
    assert await club.speak(QUESTION) and club.said == ["Às sete."]


async def test_only_an_answer_may_name_somebody():
    club = Club()
    await club.lively()
    club.reply.reply = "Boa, Norberto!"                               # whoever wrote the line, too
    await quiet(club, "names_somebody", CHAT, ran=1)
    club.reply.reply = "Boa, Zuleica!"
    club.clock.now += 1000
    await club.lively()
    await quiet(club, "names_somebody", CHAT, ran=2)
    club.reply.reply = "Às sete, Norberto."
    club.clock.now += 3600
    assert await club.speak(QUESTION)


async def test_somebody_of_the_older_conversation_is_not_named_either():
    club = Club()
    club.history.set_person("club", "55", "Quitéria Lobo")
    await club.write("fechei o registro", "55")
    club.clock.now += 80_000
    club.inner._rooms.clear()
    await club.lively()
    club.reply.reply = "A Quitéria já fechou."
    await quiet(club, "names_somebody", CHAT, ran=1)


async def test_it_does_not_say_the_same_again():
    def repeats(text, lines):
        return repeats_a_bot_line(text, lines, content_words=lambda t: t.lower().strip(".?").split(), overlap=0.6)

    club = Club(repeats=repeats)
    await club.bot_says("Quem já plantou tomate cereja?", "n1")
    club.clock.now += 90_000
    club.inner._rooms.clear()                                          # only the long store remembers
    await club.lively()
    club.reply.reply = "Quem já plantou tomate?"
    await quiet(club, "repeats_the_bot", CHAT, ran=1)
    club.clock.now += 1000
    await club.lively()
    club.reply.reply = "Qual adubo rende mais?"
    assert await club.speak(CHAT)
    club.reply.reply = "Quem já plantou tomate?"
    club.clock.now += 3600
    assert (await club.speak(QUESTION)).mode == "question"             # the answer to a question may repeat


@pytest.mark.parametrize("change", ["store", "rule", "rule says one", "rule says none"])
async def test_whether_it_repeats_cannot_be_told(change, caplog):
    club = Club()
    await club.lively()
    reason, op = "history_unreadable", {"store": "bot_lines", "rule": "repeats"}.get(change)
    if change == "store":
        club.reply.reply = "Que horta."
        real = club.history.read_room

        async def read_room(*args, bot_only=False, **kwargs):
            return await (aboom() if bot_only else real(*args, **kwargs))

        club.history.read_room = read_room
    elif change == "rule":
        club.wire(repeats=boom)
    else:
        club.wire(repeats=lambda text, lines: 1 if change == "rule says one" else None)
        reason = "repeats_the_bot"
    await quiet(club, reason, CHAT, ran=1)
    assert [r.getMessage() for r in caplog.records if r.levelname == "WARNING"] == (
        [f"event=group_engage_step_failed op={op} error=RuntimeError"] if op else [])


async def test_a_room_that_keeps_no_history_is_compared_with_its_own_lines():
    seen = []
    club = Club(repeats=lambda text, lines: seen.append([ln.text for ln in lines]) or False)
    club.history.read_room = aboom
    club.group = club.row(keep_history=False)
    await club.lively()
    assert await club.speak(CHAT) and seen == [["plantei couve no canteiro novo", "a minha já deu folha grande",
                                                "com essa chuva cresce rápido"]]
    off = Club()
    off.buffer._enabled = lambda: False
    off.history.read_room = aboom
    await off.lively()
    assert await off.speak(CHAT)
    plain = Club()
    plain.wire(buffer=plain.inner)
    await plain.lively()
    assert await plain.speak(CHAT)


# ── while it was thinking ─────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("event, reason", [
    ("it answered a call", "bot_spoke_meanwhile"), ("another turn spoke", "bot_spoke_meanwhile"),
    ("the team wrote", "team_active"), ("a request", "hushed"), ("sad news", "sad_news"),
    ("the store broke", "store_down"),
    ("the buffer broke", "room_unreadable")])
async def test_what_happened_meanwhile(event, reason):
    club = Club()

    async def during():
        club.clock.now += 5
        if event == "it answered a call":
            await club.bot_says("Às oito no domingo.", "c1")
        elif event == "another turn spoke":
            await club.brakes.claim_speech(ROOM, before="")
        elif event == "the team wrote":
            await club.hear("abre às oito hoje", "13", team=True)
        elif event == "a request":
            await club.hear(STOP, "12")
        elif event == "sad news":
            await club.hear(SAD, "12")
        elif event == "the store broke":
            club.redis.fail = True
        else:
            club.buffer.recent = aboom

    club.during = during
    await quiet(club, reason, ran=1)


async def test_the_lines_of_the_members_meanwhile_change_nothing():
    club = Club()

    async def during():
        await club.write("acho que às sete", "12")

    club.during = during
    await club.bot_says("O adubo chegou.", "n1")
    assert await club.speak(QUESTION)


async def test_two_turns_at_once_send_one_text():
    club = Club()
    club.wire(brakes=Brakes(RedisMarks(club.redis), keys=club.keys, families=FAMILIES, clock=club.clock,
                            limits=live(interval_s=1)))
    both = asyncio.Event()

    async def during():
        if len(club.ran) == 2:
            both.set()
        await both.wait()

    club.during = during
    first = asyncio.ensure_future(club.speak(QUESTION))
    for _ in range(200):
        await asyncio.sleep(0)
    club.clock.now += 1
    outs = [await club.speak(QUESTION, "12"), await first]
    assert len(club.ran) == 2 and len(club.said) == 1
    assert sorted(o.reason for o in outs) == ["", "bot_spoke_meanwhile"]


# ── the send ──────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("sent", [SendResult(ok=False), None, SimpleNamespace(ok=1, message_ids=["x"]), "ok"],
                         ids=["refused", "none", "not true", "text"])
async def test_a_send_the_channel_did_not_take(sent):
    club = Club()

    async def say(text):
        return sent

    msg, line = club.message(QUESTION)
    out = await club.unasked.speak(tenant_id="club", group=club.group, msg=msg, line=line, enabled=True,
                                   run=club.run, say=say)
    assert out.reason == "send_failed" and not await club.inner.recent(*ROOM)
    assert await club.brakes.spoke(ROOM) not in ("", None)              # it may have been delivered


async def test_a_send_that_raises(caplog):
    club = Club()
    msg, line = club.message(QUESTION)
    with caplog.at_level(logging.DEBUG):
        out = await club.unasked.speak(tenant_id="club", group=club.group, msg=msg, line=line, enabled=True,
                                       run=club.run, say=aboom)
    assert out.reason == "send_failed" and [r.getMessage() for r in caplog.records] == [
        "event=group_engage_step_failed op=say error=RuntimeError",
        "event=group_engage_silent reason=send_failed stop=none"]


async def test_what_was_said_was_said_whatever_fails_after_it(caplog):
    class Sent:
        ok = True

        @property
        def message_ids(self):
            raise RuntimeError(SECRET)

    club = Club()

    async def say(text):
        club.redis.fail = True
        return Sent()

    msg, line = club.message(QUESTION)
    out = await club.unasked.speak(tenant_id="club", group=club.group, msg=msg, line=line, enabled=True,
                                   run=club.run, say=say)
    assert out.mode == "question"
    assert [r.getMessage() for r in caplog.records if r.levelname == "WARNING"] == [
        "event=group_engage_step_failed op=remember error=RuntimeError"]
    club.redis.fail = False
    assert await club.brakes.spoke(ROOM) not in ("", None)


@pytest.mark.parametrize("ids", [[], None, ["", "b2"], ["b1", "b2"]], ids=["none", "missing", "blank", "two"])
async def test_the_mark_names_the_first_line_that_has_an_id(ids, caplog):
    club = Club()

    async def say(text):
        return SendResult(ok=True, message_ids=ids)

    msg, line = club.message(QUESTION)
    assert await club.unasked.speak(tenant_id="club", group=club.group, msg=msg, line=line, enabled=True,
                                    run=club.run, say=say)
    named = await club.brakes.spoke(ROOM)
    assert named == {"b1": "bot:b1", "": "bot:b2"}[ids[0]] if ids else named.startswith("pending-")
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


# ── the outcome ───────────────────────────────────────────────────────────────────────────────────
def test_an_outcome_is_one_word_of_the_closed_lists():
    for bad in ({}, {"mode": "question", "reason": "off"}, {"mode": "shout"}, {"reason": "because"}):
        with pytest.raises(ValueError):
            Outcome(**bad)
    assert all(Outcome(mode=m) for m in MODES) and not any(Outcome(reason=r) for r in REASONS)
    assert "às sete" not in repr(Outcome(mode="question", reply="às sete", sent="às sete"))
    assert {Outcome(mode="question", reply=["às sete"], sent=["às sete"])} == {Outcome(mode="question")}
    with pytest.raises(dataclasses.FrozenInstanceError):
        Outcome(reason="off").mode = "question"
    with pytest.raises(dataclasses.FrozenInstanceError):
        Heard().hush = True
    written = {v for k, v in vars(module).items() if k.startswith("REASON_")}
    assert written <= REASONS and len(REASONS) == 34


@pytest.mark.parametrize("which", ["sayable_stops", "known_stops"])
def test_the_stops_are_collections(which):
    with pytest.raises(ValueError):
        Club().wire(**{which: "done"})


# ── whose it is ───────────────────────────────────────────────────────────────────────────────────
async def test_two_tenants_that_share_a_room_id_share_nothing():
    redis = LiveRedis(Clock())
    club, rival = Club(redis=redis), Club(tenant="rival", redis=redis)
    for _ in range(3):
        await club.speak(QUESTION)
        redis.clock.now += 900
    await club.hear(STOP, team=True)
    await club.hear(SAD)
    await quiet(club, "team_active", ran=2)
    assert await rival.speak(QUESTION) and rival.ran[0][1].startswith("rival:")


async def test_a_flood_of_rooms_and_of_lines_is_bounded():
    """Rooms nobody registered and rooms that are off leave nothing; a room that is on, seven keys at most."""
    club = Club()
    for i in range(300):
        club.clock.now += 1
        msg, line = club.message(QUESTION, conversation_id=f"room-{i}")
        for group in (None, club.group):
            assert not await club.unasked.speak(tenant_id="club", group=group, msg=msg, line=line, enabled=True,
                                                run=club.run, say=club.say)
            assert await club.unasked.hear(tenant_id="club", group=group, msg=msg, line=line, enabled=True,
                                           team=True) == Heard()
    assert club.marks() == {}
    for i in range(300):
        club.clock.now += 7
        text = (QUESTION, CHAT, STOP, SAD)[i % 4] if i > 150 else QUESTION
        await club.hear(text, "12", team=i % 50 == 0)
        await club.speak(text, "12")
    assert 0 < len(club.marks()) <= 7 and all(club.redis.ttl(k) > 0 for k in club.redis.keys())
    assert len(club.ran) <= LIVE.daily_cap and len(club.brakes._unwritten) == 0
