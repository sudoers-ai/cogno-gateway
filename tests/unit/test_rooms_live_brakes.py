"""The brakes of a room: each one ends by itself, one tenant's are never another's, and one that nobody can
read is on."""

from __future__ import annotations

import asyncio
import dataclasses
import logging

import pytest

from cogno_gateway.rooms.buffer import RedisRoomBuffer
from cogno_gateway.rooms.keys import ROOM as ROOM_SHAPE
from cogno_gateway.rooms.keys import KeyFamily, RoomKeyError, RoomKeys
from cogno_gateway.rooms.live import brakes as module
from cogno_gateway.rooms.live.brakes import (
    SLOT_REASONS,
    SPEECH_REASONS,
    Brakes,
    InMemoryMarks,
    LiveFamilies,
    MarksFull,
    RedisMarks,
)
from tests.unit.live_fakes import FAMILIES, LIVE, ROOM, LiveRedis, live, live_keys
from tests.unit.rooms_fakes import LIMITS, Clock, digits_only

SECRET = "redis://user:secret@db"


@pytest.fixture(params=["redis", "redis, bytes", "memory"])
def store(request):
    """The same contract, over each store: ``(marks, clock)``."""
    clock = Clock()
    if request.param == "memory":
        return InMemoryMarks(max_keys=100, clock=clock), clock
    return RedisMarks(LiveRedis(clock, decode=request.param == "redis")), clock


def brakes(marks, clock=None, limits=LIVE, **more) -> Brakes:
    return Brakes(marks, keys=live_keys(), families=FAMILIES, limits=limits, clock=clock or Clock(), **more)


class Broken:
    """A store that raises, with an address in what it says, from the ``after``-th call on."""

    def __init__(self, inner=None, after=0):
        self.inner, self.left = inner, after

    def __getattr__(self, name):
        async def call(*args, **kwargs):
            self.left -= 1
            if self.left < 0:
                raise ConnectionError(SECRET)
            return await getattr(self.inner, name)(*args, **kwargs)
        return call


# ── the store ─────────────────────────────────────────────────────────────────────────────────────
async def test_a_mark_ends_by_itself(store):
    marks, clock = store
    await marks.put("k", "one", ttl_s=10)
    assert await marks.get("k") == "one" and await marks.get("other") is None
    clock.now += 9
    await marks.put("k", "two", ttl_s=10)                    # written again, the span starts again
    clock.now += 9
    assert await marks.get("k") == "two"
    clock.now += 1
    assert await marks.get("k") is None


async def test_only_one_takes_a_mark(store):
    marks, clock = store
    assert [await marks.take("k", ttl_s=10), await marks.take("k", ttl_s=10)] == [True, False]
    clock.now += 9
    assert await marks.take("k", ttl_s=10) is False         # being refused does not make it longer
    clock.now += 1
    assert await marks.take("k", ttl_s=10) is True


async def test_a_count_starts_its_span_once(store):
    marks, clock = store
    assert [await marks.count("k", ttl_s=10) for _ in range(3)] == [1, 2, 3]
    clock.now += 9
    assert await marks.count("k", ttl_s=10) == 4
    clock.now += 1
    assert await marks.count("k", ttl_s=10) == 1


async def test_a_swap_says_what_was_there(store):
    marks, clock = store
    assert await marks.swap("k", "one", ttl_s=10) is None
    clock.now += 9
    assert await marks.swap("k", "two", ttl_s=10) == "one"
    clock.now += 9
    assert await marks.get("k") == "two"
    clock.now += 1
    assert await marks.swap("k", "three", ttl_s=10) is None


async def test_a_count_is_never_left_without_its_end():
    """Whatever breaks between the commands: either both were applied or none was."""
    for after in range(5):
        redis = LiveRedis(Clock())
        redis.breaks_after = after
        try:
            await RedisMarks(redis).count("k", ttl_s=10)
        except ConnectionError:
            pass
        assert redis.keys() == [] or redis.ttl("k") == 10, after


@pytest.mark.parametrize("answer", ["", "yes", 1, 0, [], object()],
                         ids=["empty", "word", "one", "zero", "list", "object"])
async def test_an_answer_that_is_no_answer_raises(answer):
    class Odd:
        async def set(self, *args, **kwargs):
            return answer

    with pytest.raises(ValueError):
        await RedisMarks(Odd()).put("k", "v", ttl_s=1)
    with pytest.raises(ValueError):
        await RedisMarks(Odd()).take("k", ttl_s=1)


async def test_a_write_that_was_not_done_is_a_failure():
    class Says:
        def __init__(self, answer):
            self.answer = answer

        async def set(self, *args, **kwargs):
            return self.answer

        get = set

    for no in (None, False):
        with pytest.raises(ValueError):
            await RedisMarks(Says(no)).put("k", "v", ttl_s=1)
        assert await RedisMarks(Says(no)).take("k", ttl_s=1) is False
    for yes in (True, "OK", b"OK"):
        await RedisMarks(Says(yes)).put("k", "v", ttl_s=1)
        assert await RedisMarks(Says(yes)).take("k", ttl_s=1) is True
    for odd in (7, True, ["v"]):
        with pytest.raises(ValueError):
            await RedisMarks(Says(odd)).get("k")
    assert await RedisMarks(Says(b"\xff")).get("k")               # some mark is there, whatever it says


@pytest.mark.parametrize("answer", [0, -1, None, True, "2", 1.5], ids=["0", "neg", "none", "bool", "text", "1.5"])
async def test_a_count_that_is_no_count_raises(answer):
    class Pipe:
        def set(self, *args, **kwargs):
            return self

        incr = set

        async def execute(self):
            return [True, answer]

    class Odd:
        def pipeline(self, transaction):
            assert transaction is True
            return Pipe()

    with pytest.raises(ValueError):
        await RedisMarks(Odd()).count("k", ttl_s=1)


# ── the store of one process ──────────────────────────────────────────────────────────────────────
async def test_the_store_of_one_process_never_grows_past_its_limit():
    clock = Clock()
    marks = InMemoryMarks(max_keys=3, clock=clock)
    for i in range(3):
        await marks.put(f"k{i}", "v", ttl_s=10 + i)
    for write in (marks.put("x", "v", ttl_s=1), marks.take("x", ttl_s=1), marks.count("x", ttl_s=1),
                  marks.swap("x", "v", ttl_s=1)):
        with pytest.raises(MarksFull):
            await write
    assert len(marks) == 3 and await marks.get("k0") == "v"        # none was thrown out
    await marks.put("k0", "again", ttl_s=10)                       # one that is there may be written
    clock.now += 11
    await marks.put("x", "v", ttl_s=5)                             # and an ended one leaves its place
    assert len(marks) == 2 and await marks.get("k2") == "v"


async def test_a_full_store_does_not_look_at_every_mark_again_and_again():
    clock = Clock()
    marks = InMemoryMarks(max_keys=50, clock=clock)
    for i in range(50):
        await marks.put(f"k{i}", "v", ttl_s=100)
    looked = 0

    class Watched(dict):
        def items(self):
            nonlocal looked
            looked += 1
            return super().items()

    marks._kept = Watched(marks._kept)
    for i in range(500):
        with pytest.raises(MarksFull):
            await marks.put(f"x{i}", "v", ttl_s=100)
    assert looked == 0 and len(marks) == 50
    clock.now += 100
    await marks.put("x", "v", ttl_s=100)
    assert looked == 1 and len(marks) == 1


@pytest.mark.parametrize("bad", [0, -1, None, True, 1.5], ids=["zero", "negative", "none", "bool", "fraction"])
def test_the_store_of_one_process_needs_its_limit(bad):
    with pytest.raises(ValueError, match="max_keys"):
        InMemoryMarks(max_keys=bad)


class Unlooked(dict):
    def items(self):
        raise AssertionError("every mark was looked at again")


async def test_a_mark_that_was_renewed_does_not_make_room():
    clock = Clock()
    marks = InMemoryMarks(max_keys=2, clock=clock)
    await marks.put("a", "v", ttl_s=10)
    await marks.put("b", "v", ttl_s=30)
    clock.now += 5
    await marks.put("a", "v", ttl_s=20)
    clock.now += 5                                                 # when «a» would have ended
    for _ in range(2):
        with pytest.raises(MarksFull):
            await marks.put("x", "v", ttl_s=9)
        assert len(marks) == 2
        marks._kept = Unlooked(marks._kept)                        # the second time it knows when to look again
    marks._kept = dict(marks._kept)
    clock.now += 15                                                # «a» ends before «b», and is let go of
    await marks.put("x", "v", ttl_s=9)
    assert await marks.get("a") is None and await marks.get("b") == "v" and await marks.get("x") == "v"


async def test_a_clock_that_tells_no_time_is_a_store_that_is_down():
    marks = InMemoryMarks(max_keys=3, clock=lambda: float("nan"))
    with pytest.raises(ValueError):
        await marks.get("k")
    assert await brakes(marks).hushed(ROOM) is None


# ── the wiring ────────────────────────────────────────────────────────────────────────────────────
def test_the_families_have_to_be_declared():
    with pytest.raises(ValueError):
        Brakes(None, keys=live_keys(), families=LiveFamilies.under("other"), limits=LIVE)
    for lost in range(7):
        rest = tuple(f for i, f in enumerate(FAMILIES.table()) if i != lost)
        keys = RoomKeys(room_prefix="room", private_prefix="dm", families=rest, canonical_person=digits_only)
        with pytest.raises(ValueError):
            Brakes(None, keys=keys, families=FAMILIES, limits=LIVE)


def test_seven_families_with_seven_names():
    table = LiveFamilies.under("room").table()
    names = ("team", "hush", "sad", "spoke", "interval", "day", "hour")
    assert table == tuple(KeyFamily(f"room_live_{name}", ROOM_SHAPE) for name in names)
    with pytest.raises(dataclasses.FrozenInstanceError):
        LiveFamilies.under("room").team = "x"
    assert brakes(None).limits is LIVE


# ── quiet ─────────────────────────────────────────────────────────────────────────────────────────
QUIET = [("note_team", "team_active", LIVE.team_quiet_s), ("note_hush", "hushed", LIVE.hush_s),
         ("note_sad", "sad", LIVE.sad_s)]


@pytest.mark.parametrize("note, read, span", QUIET)
async def test_a_room_is_quiet_for_the_whole_span_from_the_last_time(store, note, read, span):
    marks, clock = store
    it = brakes(marks, clock)
    assert await getattr(it, read)(ROOM) is False
    assert await getattr(it, note)(ROOM) is True
    clock.now += span - 1
    assert await getattr(it, note)(ROOM) is True and await getattr(it, read)(ROOM) is True
    clock.now += span - 1
    assert await getattr(it, read)(ROOM) is True
    clock.now += 1
    assert await getattr(it, read)(ROOM) is False


async def test_the_three_are_told_apart():
    it = brakes(InMemoryMarks(max_keys=9))
    for note, read, _span in QUIET:
        assert await getattr(it, read)(ROOM) is False
        await getattr(it, note)(ROOM)
        assert await getattr(it, read)(ROOM) is True


@pytest.mark.parametrize("marks, error", [(None, "_NoStore"), (Broken(), "ConnectionError")],
                         ids=["no store", "a store that is down"])
async def test_with_no_store_every_brake_is_on(marks, error, caplog):
    it = brakes(marks)
    with caplog.at_level(logging.DEBUG):
        for _note, read, _span in QUIET:
            assert await getattr(it, read)(ROOM) is None
        assert await it.spoke(ROOM) is None
        assert await it.claim_speech(ROOM, before="") == "store_down"
        assert await it.take_slot(ROOM, follow_up=False) == ("store_down", 0)
        assert await it.take_slot(ROOM, follow_up=True) == ("store_down", 0)
        assert await it.name_line(ROOM, "bot:1") is False
        for note, _read, _span in QUIET:
            assert await getattr(it, note)(ROOM) is False
    assert {r.levelname for r in caplog.records} == {"WARNING"}
    assert [r.getMessage() for r in caplog.records] == [
        f"event=group_engage_store_failed op={op} error={error}" for op in (
            "team_active", "hushed", "sad", "spoke", "claim_speech", "take_slot", "take_slot", "name_line",
            "note_team", "note_hush", "note_sad")]


@pytest.mark.parametrize("note, read, span", QUIET)
async def test_a_brake_the_store_did_not_take_is_kept_for_its_whole_span(note, read, span):
    """The store fails once and is back at once: it knows nothing of the request, and this process does. The
    first read tells the store, for what is left."""
    clock = Clock()
    marks = InMemoryMarks(max_keys=9, clock=clock)
    it = brakes(marks, clock)
    it._marks = Broken()
    assert await getattr(it, note)(ROOM) is False
    it._marks, other = marks, brakes(marks, clock)
    assert len(marks) == 0 and await getattr(other, read)(ROOM) is False     # nobody told it yet
    clock.now += 7.5
    assert await getattr(it, read)(("club", "whatsapp", "room-778")) is False
    assert len(marks) == 1 and await getattr(it, read)(ROOM) is True
    clock.now += span - 8.5
    assert await getattr(it, read)(ROOM) is True and await getattr(other, read)(ROOM) is True
    clock.now += 1.5                                               # the store counts whole seconds: up, not down
    assert await getattr(it, read)(ROOM) is False and await getattr(other, read)(ROOM) is False


async def after_an_outage(rooms):
    """A process that was asked for silence in these rooms while the store was down, and the store it is back to."""
    clock = Clock()
    marks = InMemoryMarks(max_keys=99, clock=clock)
    it = brakes(Broken(), clock)
    for room in rooms:
        assert await it.note_hush(("club", "whatsapp", room)) is False
    it._marks = marks
    return it, marks, clock


async def test_what_the_store_already_holds_is_never_made_shorter():
    it, marks, clock = await after_an_outage(["1"])
    clock.now += 60
    other = brakes(marks, clock)
    assert await other.note_hush(("club", "whatsapp", "1")) is True          # asked again, and to another process
    assert await it.hushed(("club", "whatsapp", "2")) is False
    clock.now += LIVE.hush_s - 1
    assert await other.hushed(("club", "whatsapp", "1")) is True
    assert await it.hushed(("club", "whatsapp", "1")) is True


async def test_a_brake_is_offered_until_the_store_answers_and_then_no_more():
    it, marks, clock = await after_an_outage(["1", "2", "3"])
    asked = []

    class Counting(Broken):
        def __getattr__(self, name):
            asked.append(name)
            return super().__getattr__(name)

    first, second, elsewhere = [("club", "whatsapp", room) for room in ("1", "2", "9")]
    it._marks = Counting()                                         # down: one try per read, and nothing is lost
    assert await it.hushed(elsewhere) is None and await it.hushed(first) is True and asked == ["take"] * 2
    it._marks, asked[:] = Counting(marks, after=1), []             # it takes one and is down again
    assert await it.hushed(first) is True and asked == ["take"] * 2 and len(marks) == 1
    it._marks, asked[:] = Counting(marks, after=99), []
    assert await it.hushed(elsewhere) is False and asked == ["take", "take", "get"] and len(marks) == 3
    asked.clear()
    assert await it.hushed(second) is True and await it.hushed(elsewhere) is False and asked == ["get"]
    clock.now += LIVE.hush_s
    ended, marks, clock = await after_an_outage(["1"])
    clock.now += LIVE.hush_s
    assert await ended.hushed(elsewhere) is False and len(marks) == 0        # what ended is not offered


async def test_with_nothing_to_offer_no_brake_is_looked_at():
    it, marks, _clock = await after_an_outage(["1"])
    looked = []
    real, it._unwritten.owed = it._unwritten.owed, lambda now: looked.append(now) or real(now)
    for _ in range(4):
        assert await it.hushed(ROOM) is False
    assert len(looked) == 1 and len(marks) == 1
    fresh = brakes(marks)
    fresh._unwritten.owed = None                                   # it would raise, and the answer would be None
    assert await fresh.hushed(ROOM) is False
    it._unwritten.offered("a key that ended meanwhile", 5.0)
    assert len(it._unwritten) == 1


async def test_a_request_repeated_while_the_first_is_being_offered_is_offered_too():
    it, marks, clock = await after_an_outage(["1"])
    here, taken = ("club", "whatsapp", "1"), []

    class Slow(Broken):
        def __getattr__(self, name):
            async def take(key, *, ttl_s):
                taken.append(ttl_s)
                if len(taken) == 1:
                    clock.now += 5
                    it._marks = Broken()
                    assert await it.note_hush(here) is False
                    it._marks = self
                return True
            return take if name == "take" else super().__getattr__(name)

    it._marks = Slow(marks, after=99)
    assert await it.hushed(here) is True and await it.hushed(here) is True and await it.hushed(here) is True
    assert taken == [LIVE.hush_s] * 2


async def test_a_round_that_was_cancelled_is_made_again():
    it, marks, _clock = await after_an_outage(["1"])

    class Stuck:
        async def take(self, key, *, ttl_s):
            raise asyncio.CancelledError

    it._marks = Stuck()
    with pytest.raises(asyncio.CancelledError):
        await it.hushed(ROOM)
    it._marks = marks
    assert await it.hushed(ROOM) is False and len(marks) == 1


async def test_a_flood_of_brakes_nobody_took_is_bounded_and_quiets_every_room(monkeypatch):
    monkeypatch.setattr(module, "_UNWRITTEN", 5)
    clock = Clock()
    marks = InMemoryMarks(max_keys=9, clock=clock)
    it = brakes(marks, clock)
    it._marks = Broken()
    for i in range(500):
        assert await it.note_sad(("club", "whatsapp", f"r{i}")) is False
    assert len(it._unwritten) == 5
    it._marks = marks
    # Of 495 rooms nobody knows any more which ones they are, so until the last brake would have ended:
    assert await it.hushed(ROOM) is None and await it.sad(("club", "whatsapp", "r499")) is None
    clock.now += LIVE.sad_s - 1
    assert await it.hushed(ROOM) is None
    clock.now += 1
    assert await it.hushed(ROOM) is False and await it.sad(("club", "whatsapp", "r499")) is False


@pytest.mark.parametrize("tells", ["no number", "nothing"])
async def test_a_brake_lost_with_no_clock_quiets_every_room_for_good(tells, caplog):
    now = {}

    def clock():
        return float("nan") if tells == "no number" and not now else now["is"]

    it = brakes(None, clock)
    assert await it.note_hush(ROOM) is False and len(caplog.records) == 1
    assert await it.hushed(ROOM) is None and len(caplog.records) == 1        # it is the clock, not the store
    now["is"] = 2_000_000.0
    it._marks = InMemoryMarks(max_keys=9, clock=clock)
    assert await it.hushed(("other", "whatsapp", "1")) is None


async def test_a_clock_that_raises_is_a_brake_that_is_on():
    def clock():
        raise OSError(SECRET)

    it = brakes(RedisMarks(LiveRedis(Clock())), clock)
    assert await it.hushed(ROOM) is None and await it.note_hush(ROOM) is True


# ── how often ─────────────────────────────────────────────────────────────────────────────────────
async def test_the_interval_the_hour_and_the_day(store):
    marks, clock = store
    it = brakes(marks, clock)                                      # 900 s apart, 2 in an hour, 4 in a day
    said = []
    for step in (0, 899, 1, 900, 900, 900, 1, 900, 900 * 92):
        clock.now += step
        said.append(await it.take_slot(ROOM, follow_up=False))
    assert said == [("granted", 1), ("interval", 0), ("granted", 2), ("hourly_cap", 3), ("hourly_cap", 4),
                    ("daily_cap", 5), ("interval", 0), ("daily_cap", 6), ("granted", 1)]
    assert {reason for reason, _n in said} < SLOT_REASONS


async def test_going_on_does_not_wait_for_the_interval_and_counts_like_any_other():
    it = brakes(InMemoryMarks(max_keys=9))
    assert await it.take_slot(ROOM, follow_up=True) == ("granted", 1)
    assert await it.take_slot(ROOM, follow_up=False) == ("granted", 2)      # it took no interval either
    assert await it.take_slot(ROOM, follow_up=True) == ("hourly_cap", 3)


@pytest.mark.parametrize("follow_up", [1, "yes", None], ids=["one", "text", "none"])
async def test_only_the_literal_true_skips_the_interval(follow_up):
    it = brakes(InMemoryMarks(max_keys=9))
    await it.take_slot(ROOM, follow_up=False)
    assert await it.take_slot(ROOM, follow_up=follow_up) == ("interval", 0)


async def test_a_day_that_is_over_does_not_touch_the_hour():
    redis = LiveRedis(Clock())
    it = brakes(RedisMarks(redis), redis.clock, live(daily_cap=1, hourly_cap=9))
    for _ in range(5):
        await it.take_slot(ROOM, follow_up=True)
    assert [redis.data[k] for k in redis.keys()] == [5, 1]                   # the day, the hour


@pytest.mark.parametrize("after", range(3))
async def test_a_slot_is_granted_only_when_all_three_answered(after):
    it = brakes(Broken(InMemoryMarks(max_keys=9), after))
    assert (await it.take_slot(ROOM, follow_up=False))[0] == "store_down"


async def test_many_at_once_get_no_more_than_the_cap(store):
    marks, clock = store
    it = brakes(marks, clock, live(daily_cap=5, hourly_cap=3))
    said = await asyncio.gather(*(it.take_slot(ROOM, follow_up=True) for _ in range(40)))
    assert sum(reason == "granted" for reason, _n in said) == 3
    assert sum((await asyncio.gather(*(marks.take("k", ttl_s=9) for _ in range(40))))) == 1


# ── what it said ──────────────────────────────────────────────────────────────────────────────────
async def test_the_word_is_claimed_once(store):
    marks, clock = store
    it = brakes(marks, clock)
    assert await it.spoke(ROOM) == ""
    first, second = [await it.claim_speech(ROOM, before="") for _ in range(2)]
    assert (first, second) == ("claimed", "taken") and {first, second, "store_down"} == SPEECH_REASONS
    mark = await it.spoke(ROOM)
    assert mark and not mark.startswith("bot:")
    assert await it.claim_speech(ROOM, before=mark) == "claimed" and await it.spoke(ROOM) != mark
    assert await it.name_line(ROOM, "bot:9") is True and await it.spoke(ROOM) == "bot:9"
    assert await it.claim_speech(ROOM, before="bot:8") == "taken"
    clock.now += LIVE.spoke_s
    assert await it.spoke(ROOM) == ""
    assert await it.claim_speech(ROOM, before="bot:9") == "claimed"            # nobody spoke since


@pytest.mark.parametrize("line_id", ["", "  ", None, True, 1.5], ids=["empty", "blank", "none", "bool", "fraction"])
async def test_a_line_with_no_id_does_not_erase_the_claim(store, line_id):
    marks, clock = store
    it = brakes(marks, clock)
    assert await it.claim_speech(ROOM, before="") == "claimed"
    mark = await it.spoke(ROOM)
    with pytest.raises(RoomKeyError):
        await it.name_line(ROOM, line_id)
    assert await it.spoke(ROOM) == mark != ""
    assert await it.claim_speech(ROOM, before="") == "taken"        # of two turns, still only one speaks


async def test_of_two_that_thought_at_once_one_speaks(store):
    marks, clock = store
    it = brakes(marks, clock)
    said = await asyncio.gather(*(it.claim_speech(ROOM, before="") for _ in range(20)))
    assert sorted(said) == ["claimed"] + ["taken"] * 19


async def test_a_claim_and_the_name_of_the_line_last_the_same():
    redis = LiveRedis(Clock())
    it = brakes(RedisMarks(redis), redis.clock)
    await it.claim_speech(ROOM, before="")
    assert [redis.ttl(k) for k in redis.keys()] == [LIVE.spoke_s]
    redis.clock.now += 500
    await it.name_line(ROOM, "bot:9")
    assert [redis.ttl(k) for k in redis.keys()] == [LIVE.spoke_s]


# ── whose it is ───────────────────────────────────────────────────────────────────────────────────
async def everything(it, where):
    await it.note_team(where)
    await it.note_hush(where)
    await it.note_sad(where)
    await it.take_slot(where, follow_up=False)
    await it.claim_speech(where, before="")


async def state(it, where):
    return [await it.team_active(where), await it.hushed(where), await it.sad(where), bool(await it.spoke(where))]


OTHER_ROOMS = [("rival", "whatsapp", "room-777"), ("club", "telegram", "room-777"), ("club", "whatsapp", "room-77"),
               ("club", "whatsapp", "room-777:x"), ("club:whatsapp", "whatsapp", "room-777"),
               ("Club", "whatsapp", "room-777"), ("*", "whatsapp", "room-777")]


@pytest.mark.parametrize("other", OTHER_ROOMS)
async def test_one_room_never_counts_for_another(store, other):
    marks, clock = store
    it = brakes(marks, clock, live(daily_cap=1, hourly_cap=1))
    await everything(it, ROOM)
    assert await state(it, ROOM) == [True] * 4 and await state(it, other) == [False] * 4
    assert await it.take_slot(other, follow_up=True) == ("granted", 1)
    assert (await it.take_slot(ROOM, follow_up=True))[0] == "daily_cap"


@pytest.mark.parametrize("where", [("", "whatsapp", "777"), ("club", "", "777"), ("club", "whatsapp", ""),
                                   (None, "whatsapp", "777"), ("club", "whatsapp", None), (" ", "whatsapp", "7")],
                         ids=["no tenant", "no channel", "no room", "none tenant", "none room", "blank"])
async def test_a_room_with_no_name_is_one_whose_brakes_are_on(where, caplog):
    redis = LiveRedis(Clock())
    it = brakes(RedisMarks(redis), redis.clock)
    for note, _read, _span in QUIET:
        caplog.clear()
        assert await getattr(it, note)(where) is False
        assert [r.getMessage() for r in caplog.records] == [
            f"event=group_engage_store_failed op={note} error=RoomKeyError"]
    await everything(it, where)
    assert redis.keys() == [] and len(it._unwritten) == 0
    assert [await it.team_active(where), await it.hushed(where), await it.sad(where)] == [None] * 3
    assert await it.spoke(where) is None and await it.claim_speech(where, before="") == "store_down"
    assert await it.take_slot(where, follow_up=True) == ("store_down", 0)
    assert await it.name_line(where, "bot:1") is False and redis.keys() == []


async def test_a_flood_leaves_seven_keys_per_room_and_each_one_ends():
    redis = LiveRedis(Clock())
    it = brakes(RedisMarks(redis), redis.clock)
    for _ in range(300):
        redis.clock.now += 1
        for room in ("1", "2"):
            await everything(it, ("club", "whatsapp", room))
            await it.name_line(("club", "whatsapp", room), "bot:1")
    keys = redis.keys()
    assert len(keys) == 14 and all(0 < redis.ttl(k) <= 86400 for k in keys)
    redis.clock.now += 86400
    assert redis.keys() == []


async def test_the_purges_of_the_room_and_of_the_tenant_take_the_brakes():
    redis = LiveRedis(Clock())
    keys = live_keys()
    it = brakes(RedisMarks(redis), redis.clock)
    buffer = RedisRoomBuffer(redis, keys=keys, limits=LIMITS, clock=redis.clock)
    for where in (ROOM, ("club", "whatsapp", "778"), ("rival", "whatsapp", "room-777")):
        await everything(it, where)
    assert len(redis.keys()) == 21
    await buffer.purge_room(ROOM[0], ROOM[2])
    assert len(redis.keys()) == 14 and await state(it, ROOM) == [False] * 4
    await buffer.purge_tenant("club")
    assert len(redis.keys()) == 7 and await state(it, ("rival", "whatsapp", "room-777")) == [True] * 4
