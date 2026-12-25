"""The doors a turn uses, and the count of a busy room: none of them costs the turn."""

from __future__ import annotations

import itertools
import logging
import time
from types import SimpleNamespace

import pytest

from cogno_gateway.rooms.buffer import InMemoryRoomBuffer, RoomLine
from cogno_gateway.rooms.helpers import (
    best_effort_append,
    best_effort_bot_sent_within,
    best_effort_recent,
    best_effort_replied_to_bot,
    record_bot_send,
    room_digests,
    strip_speaker_label,
)
from cogno_gateway.rooms.lock import RoomBusy, count_room_busy
from cogno_gateway.types import SendResult

from tests.unit.rooms_fakes import LIMITS, Clock, bot, fold, member, room_keys

HERE = ("acme", "telegram", "r1")
SECRET = "redis://user:hunter2@cache"


class Down:
    """A buffer that answers nothing, with an exception that carries what must not be logged."""

    async def recent(self, *a, **k):
        raise ConnectionError(SECRET)

    append = is_bot_message = bot_sent_within = recent


def buffer() -> InMemoryRoomBuffer:
    return InMemoryRoomBuffer(keys=room_keys(), limits=LIMITS, clock=Clock())


@pytest.mark.parametrize("reply, shown", [
    ("Iris: hello", "hello"), ("  íris :  hello", "hello"), ("IRIS\uff1a hello", "hello"),
    ("Iris: a: b", "a: b"), ("Iris: Iris: hello", "Iris: hello"),
    ("Iris:", "Iris:"), ("Iris:  \n", "Iris:  \n"), ("", ""),
    ("Hello: Iris", "Hello: Iris"), ("Iris said: no", "Iris said: no"), ("Iris\nand: x", "Iris\nand: x"),
    ("\nIris: x", "x"), ("Iris:hello", "hello"), ("Tom\nLee: x", "Tom\nLee: x"), ("Tom Lee: x", "x"),
    ("None: x", "None: x"), (": x", ": x"), ("no label", "no label")])
def test_one_copied_label_leaves_the_start_of_a_reply(reply, shown):
    assert strip_speaker_label(reply, ["Iris", "helper", "Tom Lee", None], fold=fold) == shown


def test_no_label_to_look_for_changes_nothing():
    for labels in ([], ["", None, "  "]):
        assert strip_speaker_label("Iris: x", labels, fold=fold) == "Iris: x"


def test_a_long_reply_is_read_once():
    started = time.perf_counter()
    for reply in (" " * 200_000, "Iris" + " " * 200_000, "Iris" + " " * 200_000 + ":x"):
        strip_speaker_label(reply, ["Iris"], fold=fold)
    assert time.perf_counter() - started < 1


def test_the_digests_are_of_what_members_wrote(caplog):
    def digests(text):
        if text == "bad":
            raise ValueError(SECRET)
        return set(text.split())

    lines = [member("1", "ana", "b a"), bot("9", text="z"), member("2", "bia", "bad"), member("3", "bia", "c a"),
             member("4", "bia", None)]
    assert room_digests(lines, digests_in=digests) == ["a", "b", "c"]
    assert caplog.text.count("event=group_room_digest_failed error=ValueError") == 1 == len(caplog.records)
    assert SECRET not in caplog.text


async def test_an_absent_buffer_is_not_a_failure(caplog):
    assert await best_effort_append(None, *HERE, member("m", "ana")) is False
    assert await best_effort_recent(None, *HERE) == []
    assert await best_effort_replied_to_bot(None, *HERE, stanza_id="9") is False
    assert caplog.records == []


async def test_a_buffer_that_is_absent_or_down_gives_the_quiet_answer(caplog):
    for buf in (None, Down()):
        assert await best_effort_append(buf, *HERE, member("m", "ana")) is False
        assert await best_effort_recent(buf, *HERE) == []
        assert await best_effort_replied_to_bot(buf, *HERE, stanza_id="9") is False
        assert await best_effort_bot_sent_within(buf, *HERE, seconds=5) is True
        assert await record_bot_send(buf, *HERE, sent=SendResult(True, ["9"]), text="x", bot_label="b") is False
    # One line for each: two appends, and three reads and the span of the absent buffer.
    assert caplog.text.count("event=group_room_buffer_failed op=append error=ConnectionError") == 2
    assert caplog.text.count("event=group_room_buffer_failed op=read error=") == 4 == len(caplog.records) - 2
    assert "hunter2" not in caplog.text and "acme" not in caplog.text


async def test_a_span_nobody_can_read_is_the_quiet_answer():
    buf = buffer()
    assert await best_effort_bot_sent_within(buf, *HERE, seconds=5) is False
    for seconds in (float("nan"), -1, None):
        assert await best_effort_bot_sent_within(buf, *HERE, seconds=seconds) is True


async def test_the_calling_message_is_not_its_own_context():
    buf = buffer()
    await best_effort_append(buf, *HERE, member("m1", "ana"))
    assert await best_effort_append(buf, *HERE, member("m2", "ana")) is True
    assert [line.message_id for line in await best_effort_recent(buf, *HERE, exclude="m2")] == ["m1"]


async def test_the_bots_send_is_one_line_with_every_chunks_id():
    buf = buffer()
    assert await record_bot_send(buf, *HERE, sent=SendResult(True, ["9", "", "10"]), text="t" * 99,
                                 bot_label="helper", answered="ana", in_reply_to="m1", clock=lambda: 7.0)
    assert await buf.recent(*HERE) == [RoomLine("bot:9", "", "helper", "t" * LIMITS.line_chars, 7.0, True, "ana",
                                                ("bot:9", "bot:10"), "m1")]
    for quoted in ("9", "10"):
        assert await best_effort_replied_to_bot(buf, *HERE, stanza_id=quoted) is True
    for other in ("11", "", "bot:9"):
        assert await best_effort_replied_to_bot(buf, *HERE, stanza_id=other) is False


async def test_a_send_with_nothing_to_say_is_an_empty_line():
    buf = buffer()
    assert await record_bot_send(buf, *HERE, sent=SendResult(True, ["9"]), text=None, bot_label="b", answered=None,
                                 in_reply_to=None)
    (line,) = await buf.recent(*HERE)
    assert (line.text, line.answered, line.in_reply_to) == ("", "", "")


async def test_a_reply_to_a_line_that_left_the_context_is_still_a_reply_to_the_bot():
    buf = buffer()
    await record_bot_send(buf, *HERE, sent=SendResult(True, ["9"]), text="x", bot_label="b")
    for i in range(LIMITS.lines):
        await buf.append(*HERE, member(f"m{i}", "ana"))
    assert "bot:9" not in [line.message_id for line in await buf.recent(*HERE)]
    assert await best_effort_replied_to_bot(buf, *HERE, stanza_id="9") is True


class Odd:
    ok = 1
    message_ids = ["9"]


@pytest.mark.parametrize("sent", [
    SendResult(False, ["9"]), SendResult(True, []), SendResult(True, ["", "9"]), None, Odd(),
    SimpleNamespace(message_ids=["9"]), SimpleNamespace(ok=True, message_ids="9")],
    ids=["failed", "no id", "no first id", "none", "not a bool", "does not say", "not a list"])
async def test_a_send_that_did_not_go_out_leaves_no_line(sent):
    buf = buffer()
    assert await record_bot_send(buf, *HERE, sent=sent, text="x", bot_label="b") is False
    assert await buf.recent(*HERE) == []


async def test_a_buffer_with_no_memory_of_ids_is_asked_for_its_lines():
    class Lines:
        async def recent(self, *where):
            return [member("bot:7", "ana"), bot("8", "9"), bot(""),
                    RoomLine("bot:5", "", "helper", "x", 1.0, from_bot=True)]

    for quoted, is_the_bots in (("8", True), ("9", True), ("5", True), ("7", False), ("1", False), ("", False)):
        assert await best_effort_replied_to_bot(Lines(), *HERE, stanza_id=quoted) is is_the_bots


# ── a busy room ───────────────────────────────────────────────────────────────────────────────────

async def test_a_busy_room_reaches_both_books(caplog):
    caplog.set_level(logging.INFO)
    usage, turns = [], []

    async def on_turn(busy):
        turns.append(busy)

    await count_room_busy(tenant_id="acme", session_id="s-77", identity_id="ana", waited_ms=12.7,
                          on_usage=usage.append, on_turn=on_turn)
    assert usage == turns == [RoomBusy("acme", "s-77", "ana", 12.7)]
    assert "event=group_room_lock_timeout waited_ms=12" in caplog.text
    assert "77" not in repr(usage[0]) and "s-77" not in caplog.text and "acme" not in caplog.text


@pytest.mark.parametrize("bad_usage, bad_turn", list(itertools.product([True, False], repeat=2)))
async def test_a_book_that_fails_does_not_take_the_other(caplog, bad_usage, bad_turn):
    kept = []

    def hook(name, bad):
        def write(busy):
            if bad:
                raise RuntimeError(SECRET)
            kept.append(name)
        return write

    await count_room_busy(tenant_id="acme", session_id="s", identity_id=None, waited_ms=0,
                          on_usage=hook("usage", bad_usage), on_turn=hook("turn", bad_turn))
    assert kept == [n for n, bad in (("usage", bad_usage), ("turn", bad_turn)) if not bad]
    assert ("book=usage" in caplog.text) is bad_usage and ("book=turn" in caplog.text) is bad_turn
    assert SECRET not in caplog.text


@pytest.mark.parametrize("waited", [None, float("nan"), float("inf"), -1, "7"], ids=lambda v: repr(v))
async def test_a_wait_nobody_measured_is_none_and_never_zero(caplog, waited):
    caplog.set_level(logging.INFO)
    seen = []
    await count_room_busy(tenant_id="acme", session_id="s", identity_id="", waited_ms=waited,
                          on_usage=seen.append, on_turn=None)
    assert seen[0].waited_ms is None and "waited_ms=none" in caplog.text


@pytest.mark.parametrize("waited", [0, 0.5])
async def test_a_call_that_did_not_wait_is_a_measure(waited):
    seen = []
    await count_room_busy(tenant_id="acme", session_id="s", identity_id=None, waited_ms=waited,
                          on_usage=None, on_turn=seen.append)
    assert seen == [RoomBusy("acme", "s", "", waited)]


async def test_a_host_with_no_book_says_so(caplog):
    with pytest.raises(TypeError):
        await count_room_busy(tenant_id="acme", session_id="s", identity_id="", waited_ms=1)
    caplog.clear()
    await count_room_busy(tenant_id="acme", session_id="s", identity_id="", waited_ms=1, on_usage=None,
                          on_turn=None)
    assert caplog.records == []
