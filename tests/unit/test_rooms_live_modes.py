"""Is there a reason to speak, and which one. Every mode closes by one fact at a time, and what cannot be told
closes it too."""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace

import pytest

from cogno_gateway.rooms.live import modes
from cogno_gateway.rooms.live.modes import Faces, bot_spoke_lately, clock_agrees, engage_mode, line_reason, sad_news
from tests.unit.live_fakes import LIVE, READER, live

NOW = 50_000.0
BOTH, ANSWERING, ASKING, NONE = Faces(True, True), Faces(True, False), Faces(False, True), Faces(False, False)
CHAT, ASKED = "a couve do fundo cresceu", "que horas abre o portão?"
OWN = "bot:own"


def said(text="plantei couve hoje", age=10.0, who="12", *, bot=False, mid="m", **more):
    return SimpleNamespace(**{**dict(message_id=mid, author_id="" if bot else who, text=text, ts=NOW - age,
                                     from_bot=bot), **more})


def chatting(*ages, people=("12", "13")):
    return [said(age=age, who=people[i % len(people)], mid=f"m{i}") for i, age in enumerate(ages)]


def pick(lines, text=CHAT, *, faces=BOTH, spoke="", now=NOW, **more):
    limits = more.pop("limits", LIVE)
    return engage_mode(lines, text, now, faces=faces, reader=READER, limits=limits, spoke=spoke, **more)


# ── the switches ──────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("value", [1, "true", "on", [1], None, object()],
                         ids=["one", "true", "on", "list", "none", "object"])
def test_only_the_literal_true_turns_a_face_on(value):
    assert Faces(answering=value, asking=value) == NONE and not Faces(value, value).any
    assert ANSWERING.any and ASKING.any and BOTH.any


@pytest.mark.parametrize("change, reason", [
    ({}, "eligible"), ({"faces": NONE}, "off"), ({"text": "a" * 7}, "too_short"), ({"text": "a" * 8}, "eligible"),
    ({"text": "  " + "a" * 7 + "  "}, "too_short"), ({"text": None}, "too_short"),
    ({"mentions_someone": True}, "mentions_someone"), ({"mentions_someone": None}, "mentions_someone"),
    ({"replies_to_member": True}, "replies_to_member"), ({"replies_to_member": 0}, "replies_to_member"),
    ({"faces": ANSWERING}, "eligible"), ({"faces": ASKING}, "eligible"),
    ({"faces": NONE, "text": "", "mentions_someone": True}, "off"),
    ({"text": "", "mentions_someone": True}, "too_short"),
    ({"mentions_someone": True, "replies_to_member": True}, "mentions_someone")])
def test_whether_a_line_is_considered(change, reason):
    given = {"text": CHAT, "faces": BOTH, "mentions_someone": False, "replies_to_member": False, **change}
    assert line_reason(given.pop("text"), limits=LIVE, **given) == reason
    assert reason in modes.LINE_REASONS


def test_a_line_with_nothing_in_it_is_short_whatever_the_limit():
    for text in ("", " ", None):
        assert line_reason(text, faces=BOTH, mentions_someone=False, replies_to_member=False,
                           limits=live(min_chars=1)) == "too_short"


def test_a_face_is_not_turned_on_afterwards():
    with pytest.raises(dataclasses.FrozenInstanceError):
        ANSWERING.asking = True


def test_the_modes_that_may_not_say_the_same_again():
    assert modes.NO_REPEAT_MODES == {"comment", "ask", "follow_up"} < modes.MODES
    assert modes.MODES - modes.NO_REPEAT_MODES == {"question", "open_question"}


# ── a question to the room ────────────────────────────────────────────────────────────────────────
def test_a_question_is_answered_only_by_the_answering_face():
    assert pick([], ASKED) == pick([], ASKED, faces=ANSWERING) == "question"
    assert pick([], ASKED, spoke=OWN) == "question"                 # it answers, however lately it spoke
    assert pick([], ASKED, faces=ASKING) is None and pick([], ASKED, faces=NONE) is None


# ── going on with the one who answered ────────────────────────────────────────────────────────────
def own(text="E você, já colheu?", age=30.0, mid=OWN, **more):
    return said(text, age, bot=True, mid=mid, **more)


def test_it_goes_on_with_its_own_question_once():
    lines = [said(age=300), own()]
    assert pick(lines, spoke=OWN) == pick(lines, spoke=OWN, faces=ASKING) == "follow_up"
    assert pick(lines, ASKED, spoke=OWN) == "question"
    assert pick(lines, ASKED, spoke=OWN, faces=ASKING) == "follow_up"
    assert pick(lines, spoke=OWN, faces=ANSWERING) is None


@pytest.mark.parametrize("lines, spoke", [
    ([own()], ""), ([own()], "bot:another"), ([own()], "pending-1"), ([], OWN), ([own(mid="")], ""),
    ([own("Já colhi.")], OWN), ([own(), said(age=5)], OWN), ([own(age=400)], OWN), ([own(age=10**6)], OWN),
    ([own(ts=None)], OWN), ([own(from_bot=1)], OWN), ([own(from_bot=None)], OWN),
    ([said("E você?", mid=OWN)], OWN), ([own(mid="bot:first", age=399), own()], OWN),
    ([said(age=20, from_bot=None, mid="x"), own()], OWN),
    ([said(age=10, bot=True, mid="bot:x"), own(age=400)], OWN)],
    ids=["no mark", "another's mark", "a claim", "no lines", "no id", "no question", "not the last", "old",
         "very old", "no time", "one is not true", "unknown author", "a member's", "spoke twice",
         "maybe spoke twice", "out of order"])
def test_nothing_else_is_gone_on_with(lines, spoke):
    assert pick(lines, spoke=spoke) is None


def test_what_it_said_before_the_window_is_another_thread():
    assert pick([own(mid="bot:first", age=400), own()], spoke=OWN) == "follow_up"


# ── a question nobody answered ────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("age, mode", [(119, None), (120, "open_question"), (2400, "open_question"), (2401, None)])
def test_a_question_left_in_the_air(age, mode):
    assert pick([said(ASKED, age)]) == pick([said(CHAT, 2500), said(ASKED, age)]) == mode
    assert pick([said(ASKED, age), said(CHAT, 100)]) is None
    assert pick([said(ASKED, age)], faces=ASKING) == mode and pick([said(ASKED, age)], faces=ANSWERING) is None


@pytest.mark.parametrize("lines, text, spoke", [
    ([said(CHAT, 200)], CHAT, ""), ([said(ASKED, 200)], ASKED, ""), ([said(ASKED, 200)], CHAT, OWN),
    ([said(ASKED, 200)], CHAT, None), ([said(ASKED, 200, bot=True)], CHAT, ""), ([], CHAT, ""),
    ([said("aviso", 900, bot=True), said(ASKED, 200)], CHAT, ""),
    ([said("aviso", 900, from_bot="no"), said(ASKED, 200)], CHAT, ""), ([said(ASKED, 200, ts=None)], CHAT, "")],
    ids=["no question", "another question", "it spoke lately", "nobody can tell", "the bot's", "no lines",
         "a bot's line before", "maybe a bot's", "no time"])
def test_a_question_it_leaves_where_it_is(lines, text, spoke):
    assert pick(lines, text, faces=ASKING, spoke=spoke) is None


# ── a lively conversation ─────────────────────────────────────────────────────────────────────────
def test_a_lively_conversation_takes_a_face_and_both_take_turns():
    lines = chatting(30, 20, 10)
    assert pick(lines, faces=ANSWERING) == "comment" and pick(lines, faces=ASKING) == "ask"
    assert [pick(lines, attempt=n) for n in (1, 2, 3, 4)] == ["ask", "comment", "ask", "comment"]
    assert pick(lines) == "ask" and pick(lines, faces=NONE) is None
    assert [pick(lines, faces=ASKING, attempt=n) for n in (1, 2)] == ["ask", "ask"]
    assert [pick(lines, faces=ANSWERING, attempt=n) for n in (1, 2)] == ["comment", "comment"]


@pytest.mark.parametrize("lines, spoke", [
    (chatting(20, 10), ""), (chatting(30, 20, 10, people=("12",)), ""), (chatting(400, 20, 10), ""),
    (chatting(30, 20, 10), OWN), (chatting(30, 20, 10), None), (chatting(30, 20, 10), "pending-1"),
    ([said(age=5000, bot=True), *chatting(30, 20, 10)], ""), ([said(from_bot=None), *chatting(30, 20, 10)], ""),
    ([said(who=""), said(who=None), said(who="12")], ""), ([], ""), (None, "")],
    ids=["two lines", "one person", "one is old", "it spoke lately", "nobody can tell", "a claim",
         "a bot's line", "maybe a bot's", "authors nobody knows", "empty", "none"])
def test_a_conversation_it_does_not_join(lines, spoke):
    assert pick(lines, spoke=spoke) is None


def test_the_edge_of_lately():
    assert pick(chatting(399, 20, 10)) == "ask" and pick(chatting(400, 20, 10)) is None


def test_two_people_closing_an_arrangement_are_left_alone():
    both = [said("combinado", 30, "12"), said("te espero no portão", 20, "13"), said(age=10, who="12")]
    assert pick(both) is None
    assert pick([*both[:2], said(age=10, who="11")]) == "ask"            # a third person is there
    assert pick([both[0], *chatting(20, 10, people=("13", "12"))]) == "ask"      # only one side closed it
    assert pick([*both[:2], said("fechado", 10, "11")]) == "ask"        # and three people are a conversation


# ── the time ──────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("ts", [None, "soon", True, float("nan"), float("inf"), 10**400, NOW + 5.1],
                         ids=["none", "text", "bool", "nan", "inf", "huge", "ahead"])
def test_a_time_that_makes_no_sense_picks_nothing(ts):
    lines = [*chatting(30, 20, 10), said(ts=ts)]
    assert not clock_agrees(lines, NOW, limits=LIVE)
    assert pick(lines) is None and pick(lines, ASKED) is None


@pytest.mark.parametrize("now", [None, float("nan"), float("-inf"), "now"], ids=["none", "nan", "inf", "text"])
def test_no_time_at_all_picks_nothing(now):
    assert not clock_agrees([], now, limits=LIVE) and pick([], ASKED, now=now) is None


def test_a_little_ahead_is_only_another_machine():
    assert clock_agrees([said(age=-5)], NOW, limits=LIVE) and clock_agrees([], NOW, limits=LIVE)
    assert pick([*chatting(30, 20, 10), said(age=-5)]) == "ask"
    assert not clock_agrees([said(age=-0.1)], NOW, limits=live(clock_skew_s=0))


# ── what keeps every face quiet ───────────────────────────────────────────────────────────────────
def test_sad_news_in_the_line_or_lately_in_the_room():
    def sad(lines, text=CHAT):
        return sad_news(lines, text, NOW, reader=READER, limits=LIVE)

    news = "meu tio faleceu"
    assert sad([], news) and sad([said(news, 1499)]) and sad([said(news, 9, ts=None)])
    assert not sad([said(news, 1500)]) and not sad([said(news, 9, bot=True)]) and not sad([said()])
    assert sad([said(news, 9, from_bot=1)])


def test_whom_a_request_to_stop_follows():
    def lately(*lines):
        return bot_spoke_lately(lines, NOW, limits=LIVE)

    assert lately(said(bot=True), said()) and not lately(said(age=400, bot=True), said()) and not lately()
    assert bot_spoke_lately([said(bot=True, age=9000)], None, limits=LIVE)
    assert lately(said(from_bot=None)) and lately(said(bot=True, ts=None)) and not lately(said(ts=None))
