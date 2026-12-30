"""A burst is one turn, bounded, in order, and never two people's.

The clock is the event loop's own and it is virtual: a sleep moves it forward instead of waiting.
"""

import asyncio
import logging
import selectors
from datetime import datetime, timedelta, timezone

import pytest

from cogno_gateway.ingress.window import InboundWindow, PendingBurst

LOG = "cogno_gateway.ingress.window"
FERN, MOSS = "fern:web:v1", "moss:web:v1"


class _Selector(selectors.DefaultSelector):
    def select(self, timeout=None):
        if timeout:
            self.loop.now += timeout
        return super().select(0)


class VirtualLoop(asyncio.SelectorEventLoop):
    def __init__(self):
        self.now = 1000.0
        selector = _Selector()
        super().__init__(selector)
        selector.loop = self

    def time(self):
        return self.now


def play(scenario):
    """Run ``scenario(window_factory, elapsed)`` on the virtual clock and return what it returns."""
    loop = VirtualLoop()

    def window(**limits):
        given = {"wait_s": 5.0, "max_s": 30.0, "absolute_max_s": 60.0, "close_wait_s": 2.0,
                 "max_messages": None, "digest": lambda key: f"sha{len(key)}", "clock": loop.time, **limits}
        return InboundWindow(**given)

    try:
        return loop.run_until_complete(scenario(window, lambda: round(loop.time() - 1000.0, 3)))
    finally:
        loop.close()


def start(window, text, claims=None, key=FERN, **more):
    return asyncio.ensure_future(window.collect(key, text, claims=claims if claims is not None else [], **more))


# ── joining ──
def test_a_burst_is_one_text_in_order_and_the_owner_answers_for_every_claim():
    async def scenario(make, elapsed):
        window, claims, out = make(), ["c1"], {}
        owner = start(window, "I would like", claims, out=out)
        await asyncio.sleep(3)
        assert window.is_open(FERN) and not window.is_open(MOSS)
        assert await window.collect(FERN, "", claims=["c2"]) is None
        assert await window.collect(FERN, "two seats", claims=["c3"]) is None
        assert await owner == "I would like\ntwo seats"
        assert claims == ["c1", "c2", "c3"]
        assert out == {"team_closed": False, "notes": {}, "parts": ["I would like", "two seats"]}
        assert not window.is_open(FERN)
        return elapsed()

    assert play(scenario) == 8.0                       # five seconds of quiet after the last one


def test_the_owner_learns_which_words_came_in_which_message():
    async def scenario(make, elapsed):
        window, out, alone, nobody, off = make(), {}, {}, {}, {}
        owner = start(window, "the first\nin two lines", out=out)
        await asyncio.sleep(1)
        for text in ("the second", "", "the second"):              # one said twice is two messages
            await window.collect(FERN, text, claims=[])
        assert await owner == "the first\nin two lines\nthe second\nthe second"
        assert out["parts"] == ["the first\nin two lines", "the second", "the second"]
        assert await start(window, "one", out=alone) == "one" and alone["parts"] == ["one"]
        assert await start(window, "", out=alone) == "" and alone["parts"] == []
        await window.collect("", "of nobody", claims=[], out=nobody)
        await make(wait_s=0).collect(FERN, "at once", claims=[], out=off)
        assert nobody == off == {}
        return elapsed()

    play(scenario)


def test_two_conversations_never_share_a_window():
    async def scenario(make, elapsed):
        window = make()
        a, b = start(window, "from fern"), start(window, "from moss", key=MOSS)
        assert await asyncio.gather(a, b) == ["from fern", "from moss"]
        assert asyncio.all_tasks() == {asyncio.current_task()}       # nothing is left waiting
        return elapsed()

    assert play(scenario) == 5.0                       # a message alone waits for the quiet, no longer


def test_a_short_wait_is_a_wait():
    async def scenario(make, elapsed):
        window = make(wait_s=0.5)
        assert window.enabled
        await window.collect(FERN, "one", claims=[])
        return elapsed()

    assert play(scenario) == 0.5


@pytest.mark.parametrize("blank", ["", None])
def test_a_message_of_no_conversation_is_never_joined_to_another(blank):
    async def scenario(make, elapsed):
        window = make()
        first, second = start(window, "one", key=blank), start(window, "two", key=blank)
        assert await asyncio.gather(first, second) == ["one", "two"]
        assert await window.collect(blank, "three", claims=[], adopt_only=True) is None
        return elapsed()

    assert play(scenario) == 0.0


@pytest.mark.parametrize("wait", [0, -1, "0"])
def test_with_no_wait_every_text_comes_back_at_once(wait):
    async def scenario(make, elapsed):
        window = make(wait_s=wait)
        assert not window.enabled
        out = {}
        assert await window.collect(FERN, "one", claims=[], out=out) == "one"
        assert await window.collect(FERN, "two", claims=[], adopt_only=True) == "two"
        assert out == {}
        return elapsed()

    assert play(scenario) == 0.0


def test_a_message_that_may_only_join_opens_nothing():
    async def scenario(make, elapsed):
        window = make()
        assert await window.collect(FERN, "alone", claims=[], adopt_only=True) is None
        assert not window.is_open(FERN)
        owner = start(window, "asked")
        await asyncio.sleep(1)
        assert await window.collect(FERN, "and this", claims=[], adopt_only=True) is None
        return await owner

    assert play(scenario) == "asked\nand this"


# ── how long ──
def test_typing_holds_it_and_stopping_starts_the_wait():
    async def scenario(make, elapsed):
        window = make()
        window.touch(FERN, producing=True)             # nobody is waiting: nothing happens
        owner = start(window, "hm")
        await asyncio.sleep(4)
        window.touch(FERN, producing=True)
        await asyncio.sleep(10)
        assert not owner.done()
        window.touch(FERN, producing=False)
        await owner
        return elapsed()

    assert play(scenario) == 19.0


def test_typing_alone_never_holds_it_past_the_ceiling():
    async def scenario(make, elapsed):
        window = make()
        end = asyncio.ensure_future(_ended(start(window, "hm"), elapsed))
        while not end.done():
            window.touch(FERN, producing=True)
            await asyncio.sleep(1)
        return await end

    assert play(scenario) == 30.0


@pytest.mark.parametrize("limits,ends", [
    ({}, 60.0),                                        # a message every four seconds, for ever
    ({"absolute_max_s": 12}, 12.0),
    ({"wait_s": 50, "max_s": 50, "absolute_max_s": 12}, 12.0),        # the first message is held to it too
    ({"max_s": 1, "absolute_max_s": 7}, 7.0),          # ``max_s`` is never under ``wait_s``
])
def test_nothing_holds_it_past_the_absolute_limit(limits, ends):
    async def scenario(make, elapsed):
        window = make(**limits)
        owner = start(window, "0")
        end = asyncio.ensure_future(_ended(owner, elapsed))
        for i in range(1, 30):
            await asyncio.sleep(4)
            if owner.done():
                break
            window.touch(FERN, producing=True)
            assert await window.collect(FERN, str(i), claims=[]) is None
        return await end

    assert play(scenario) == ends


async def _ended(task, elapsed):
    await task
    return elapsed()


def test_a_window_that_is_not_full_waits():
    async def scenario(make, elapsed):
        window = make(max_messages=3)
        owner = start(window, "a")
        await asyncio.sleep(1)
        assert await window.collect(FERN, "b", claims=[]) is None
        return await owner, elapsed()

    assert play(scenario) == ("a\nb", 6.0)


def test_a_window_that_is_full_fires_and_typing_does_not_reopen_it():
    async def scenario(make, elapsed):
        window = make(max_messages=3)
        owner = start(window, "a")
        await asyncio.sleep(1)
        for text in "bc":
            assert await window.collect(FERN, text, claims=[]) is None
        window.touch(FERN, producing=True)
        assert await owner == "a\nb\nc" and elapsed() == 1.0
        alone = make(max_messages=1)
        return await alone.collect(FERN, "x", claims=[]), elapsed()

    assert play(scenario) == ("x", 1.0)


@pytest.mark.parametrize("sent,most,turns", [(5001, 20, 251), (40, 20, 2), (41, 20, 3), (3, 1, 3)])
def test_no_turn_joins_more_than_the_most_it_may(sent, most, turns):
    """All of them at once, before the first owner has had a chance to leave."""
    async def scenario(make, elapsed):
        window, owned, order = make(max_messages=most), [[f"c{i}"] for i in range(sent)], []

        async def one(i):
            text = await window.collect(FERN, str(i), claims=owned[i])
            if text is not None:
                order.append(text)
                return text, owned[i]

        got = [r for r in await asyncio.gather(*(one(i) for i in range(sent))) if r is not None]
        assert not window.is_open(FERN) and window._open == {}
        return got, order, elapsed()

    got, order, ended = play(scenario)
    assert len(got) == turns and max(len(text.split("\n")) for text, _ in got) == most
    assert "\n".join(order) == "\n".join(str(i) for i in range(sent))              # every text, once, in order
    assert [claim for _, claims in got for claim in claims] == [f"c{i}" for i in range(sent)]
    assert ended == (0.0 if sent % most == 0 else 5.0)               # the last one is not full, and waits


def test_an_owner_that_leaves_does_not_close_the_window_after_its_own():
    async def scenario(make, elapsed):
        window = make(max_messages=2)
        first = start(window, "a")
        await asyncio.sleep(1)
        assert await window.collect(FERN, "b", claims=[]) is None
        second = start(window, "c")
        assert await first == "a\nb"
        assert window.is_open(FERN)
        await asyncio.sleep(1)
        assert await window.collect(FERN, "d", claims=[]) is None
        return await second, elapsed()

    assert play(scenario) == ("c\nd", 2.0)


def test_a_message_that_may_only_join_does_not_join_a_full_window():
    async def scenario(make, elapsed):
        window = make(max_messages=2)
        owner = start(window, "a")
        await asyncio.sleep(1)
        assert await window.collect(FERN, "b", claims=[]) is None
        assert not window.is_open(FERN)
        claims = []
        assert await window.collect(FERN, "c", claims=claims, adopt_only=True) is None
        return await owner, elapsed()

    assert play(scenario) == ("a\nb", 1.0)


def test_closing_reaches_a_full_window_and_the_one_after_it():
    async def scenario(make, elapsed):
        window, outs = make(max_messages=2), [{}, {}, {}]
        first = start(window, "a", out=outs[0])
        await asyncio.sleep(1)
        assert await window.collect(FERN, "b", claims=[]) is None
        second = start(window, "c", out=outs[1])
        await asyncio.sleep(0)
        window.fire(FERN)                                            # neither owner has left yet
        assert await asyncio.gather(first, second) == ["a\nb", "c"]
        later = start(window, "d", out=outs[2])
        await asyncio.sleep(1)
        await window.fire_and_wait(FERN)
        assert await later == "d"
        return [out["team_closed"] for out in outs], elapsed()

    assert play(scenario) == ([True, True, False], 2.0)


# ── closing it ──
def test_closing_waits_for_the_owner_to_leave():
    async def scenario(make, elapsed):
        window, order = make(), []

        async def own():
            order.append(await window.collect(FERN, "first", claims=[]))

        owner = asyncio.ensure_future(own())
        await asyncio.sleep(1)
        closing = asyncio.ensure_future(window.fire_and_wait(FERN))
        await asyncio.sleep(0)
        window.touch(FERN, producing=True)                          # cannot undo the close
        assert await window.collect(FERN, "late", claims=[]) is None    # and still joins, extending nothing
        await closing
        order.append("closed")
        await owner
        await window.fire_and_wait(MOSS)
        return order, elapsed()

    assert play(scenario) == (["first\nlate", "closed"], 1.0)


@pytest.mark.parametrize("close_wait_s,held", [(2.0, 2.0), (0.25, 0.25), (0, 0.0), (-1, 0.0)])
def test_a_stuck_owner_does_not_hold_whoever_closes(close_wait_s, held, caplog):
    async def scenario(make, elapsed):
        window = make(close_wait_s=close_wait_s)
        window._open[FERN] = PendingBurst(texts=["private words"], claims=[], deadline=0.0, ceiling=0.0,
                                          woke=asyncio.Event(), closed=asyncio.Event())
        await window.fire_and_wait(FERN)
        return elapsed()

    with caplog.at_level(logging.WARNING, LOG):
        assert play(scenario) == held
    assert [r.getMessage() for r in caplog.records] == ["event=inbound_window_slow_close session_sha=sha11"]


def test_the_team_answering_closes_it_and_the_owner_is_told():
    async def scenario(make, elapsed):
        window, out = make(), {}
        window.fire(FERN)                                            # nothing open: nothing happens
        owner = start(window, "anybody there?", out=out)
        await asyncio.sleep(2)
        window.fire(FERN)
        return await owner, out["team_closed"], elapsed()

    assert play(scenario) == ("anybody there?", True, 2.0)


def test_a_shutdown_is_not_the_end_of_the_wait(caplog):
    async def scenario(make, elapsed):
        def broken(_):
            raise RuntimeError("private")

        window = make(digest=broken)
        owner = start(window, "private words")
        await asyncio.sleep(1)
        burst = window._open[FERN]
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner
        return window.is_open(FERN), burst.closed.is_set()

    with caplog.at_level(logging.WARNING, LOG):
        assert play(scenario) == (False, True)
    assert [r.getMessage() for r in caplog.records] == [
        "event=inbound_window_aborted session_sha=- buffered=1"]


# ── the records of the files ──
def test_the_record_that_arrived_last_is_kept():
    noon = datetime(2031, 5, 4, 12, tzinfo=timezone.utc)

    async def scenario(make, elapsed):
        window, out = make(), {}
        owner = start(window, "", out=out, notes={"photo": "sent 2nd", "file": "f"},
                      received_at=noon + timedelta(seconds=2))
        await asyncio.sleep(1)
        await window.collect(FERN, "", claims=[], notes={"photo": "sent 1st, read late"}, received_at=noon)
        await window.collect(FERN, "", claims=[], notes={"file": "no time given"})
        await window.collect(FERN, "", claims=[], notes={"file": "after it"}, received_at=noon)
        await owner
        return out["notes"]

    assert play(scenario) == {"photo": "sent 2nd", "file": "after it"}


def test_the_same_instant_keeps_the_one_that_joined_last():
    noon = datetime(2031, 5, 4, 12, tzinfo=timezone.utc)
    burst = PendingBurst(texts=[], claims=[], deadline=0, ceiling=0, woke=None, closed=None)
    burst.keep({"photo": 1}, noon)
    burst.keep({"photo": 2}, noon)
    burst.keep(None, noon)
    assert burst.notes == {"photo": 2}


# ── the limits themselves ──
@pytest.mark.parametrize("name", ["wait_s", "max_s", "absolute_max_s", "close_wait_s"])
@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), 10**5000, None, "soon", True],
                         ids=["nan", "inf", "-inf", "huge", "none", "text", "bool"])
def test_a_limit_is_a_finite_number(name, value):
    given = {"wait_s": 1, "max_s": 1, "absolute_max_s": 1, "close_wait_s": 1, name: value}
    with pytest.raises(ValueError, match=name):
        InboundWindow(**given, max_messages=None, digest=str)


@pytest.mark.parametrize("limits", [{"absolute_max_s": 0}, {"absolute_max_s": -5}, {"max_messages": 0},
                                    {"max_messages": -1}, {"max_messages": True}, {"max_messages": 2.0},
                                    {"max_messages": float("nan")}, {"max_messages": "3"}], ids=str)
def test_a_limit_that_would_mean_none_is_refused(limits):
    with pytest.raises(ValueError):
        InboundWindow(**{"wait_s": 1, "max_s": 1, "absolute_max_s": 1, "close_wait_s": 1,
                         "max_messages": None, "digest": str, **limits})


async def test_its_own_clock_is_the_monotonic_one(monkeypatch):
    window = InboundWindow(wait_s=0.01, max_s=0.02, absolute_max_s=1, close_wait_s=-1, max_messages=None,
                           digest=str)
    assert await asyncio.wait_for(window.collect(FERN, "one", claims=[]), timeout=5) == "one"


def test_an_open_window_does_not_show_what_was_written():
    burst = PendingBurst(texts=["private words"], claims=["fern:web:447700900123:1"], deadline=1.0, ceiling=2.0,
                         woke=None, closed=None, notes={"photo": "private file"})
    assert "private" not in repr(burst) and "4477" not in repr(burst)
