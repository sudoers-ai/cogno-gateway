"""The indicator lasts exactly as long as the turn, and never touches it."""

import asyncio

import pytest

from cogno_gateway.ingress.typing_keepalive import TypingKeepalive
from tests.unit.test_ingress_window import VirtualLoop


class Channel:
    def __init__(self, loop, *, takes=0.0, answers=True):
        self.loop, self.takes, self.answers, self.calls = loop, takes, answers, []

    async def send_typing(self, recipient):
        assert recipient == "v1"
        self.calls.append(round(self.loop.time() - 1000.0, 3))
        await asyncio.sleep(self.takes)
        if isinstance(self.answers, Exception):
            raise self.answers
        return self.answers


def turn(seconds, *, enabled=True, interval_s=4.0, **channel):
    """The times ``send_typing`` was called, for a turn of ``seconds`` and five minutes after it."""
    loop = VirtualLoop()
    made = Channel(loop, **channel)

    async def scenario():
        async with TypingKeepalive(made, "v1", enabled=enabled, interval_s=interval_s, now=loop.time):
            await asyncio.sleep(seconds)
        await asyncio.sleep(300)
        return made.calls

    try:
        return loop.run_until_complete(scenario())
    finally:
        loop.close()


def test_it_is_refreshed_until_the_turn_ends():
    assert turn(9) == [0, 4, 8]
    assert turn(1) == [0]
    assert turn(1.2, interval_s=0.5) == [0, 0.5, 1.0]


def test_the_time_of_the_call_counts_as_part_of_the_interval():
    assert turn(9, takes=1.0) == [0, 4, 8]
    assert turn(9, takes=4.0) == [0, 4, 8]
    assert turn(11, takes=5.0) == [0, 5, 10]


@pytest.mark.parametrize("answers", [False, OSError("the address")], ids=["cannot type", "raises"])
def test_a_channel_that_cannot_type_is_asked_once(answers):
    assert turn(20, answers=answers) == [0]


def test_an_answer_that_says_nothing_goes_on():
    assert turn(5, answers=None) == [0, 4]


def test_switched_off_or_without_the_method_nothing_is_called():
    assert turn(9, enabled=False) == []

    async def scenario():
        for silent in (object(), type("Odd", (), {"send_typing": "text"})()):
            async with TypingKeepalive(silent, "v1", enabled=True, interval_s=4) as keepalive:
                assert keepalive._task is None

    asyncio.run(scenario())


def test_the_error_of_the_turn_goes_through_and_the_task_is_over():
    async def scenario():
        channel = Channel(asyncio.get_running_loop())
        keepalive = TypingKeepalive(channel, "v1", enabled=True, interval_s=4)
        with pytest.raises(KeyError):
            async with keepalive:
                await asyncio.sleep(0)
                task = keepalive._task
                raise KeyError
        assert task.done() and keepalive._task is None and len(channel.calls) == 1

    asyncio.run(scenario())


def test_a_cancelled_turn_stays_cancelled():
    async def scenario():
        reached = []

        class Slow:
            async def send_typing(self, recipient):
                try:
                    await asyncio.sleep(60)
                except asyncio.CancelledError:
                    await asyncio.sleep(0.02)          # it winds down slowly
                    raise

        async def run():
            async with TypingKeepalive(Slow(), "v1", enabled=True, interval_s=4):
                await asyncio.sleep(0.01)
            reached.append("after the turn")

        task = asyncio.ensure_future(run())
        await asyncio.sleep(0.02)                      # the turn is over and is waiting for the indicator
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert reached == []

    asyncio.run(scenario())


@pytest.mark.parametrize("interval", [0, -1, float("nan"), float("inf"), 10**5000, None, "often", False],
                         ids=["zero", "negative", "nan", "inf", "huge", "none", "text", "bool"])
def test_an_interval_that_is_no_pause_is_refused(interval):
    with pytest.raises(ValueError, match="interval_s"):
        TypingKeepalive(object(), "v1", enabled=False, interval_s=interval)
