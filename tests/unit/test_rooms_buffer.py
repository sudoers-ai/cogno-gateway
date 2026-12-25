"""The room's buffer: what it keeps, for how long, once per message; and what a purge takes with it."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from cogno_gateway.rooms import _numbers, buffer
from cogno_gateway.rooms.buffer import (
    InMemoryRoomBuffer,
    RedisRoomBuffer,
    RoomBuffer,
    RoomLimits,
    RoomLine,
    bot_message_id,
    line_text,
)
from cogno_gateway.types import MessageKind

from tests.unit.rooms_fakes import LIMITS, Clock, FakeRedis, bot, limits, member, room_keys

HERE = ("acme", "telegram", "r1")
HUGE = int("9" * 4000, 16)
NOT_WHOLE = [0, -1, 1.0, 1.5, True, "5", None, float("nan"), float("inf"), HUGE, 2 ** 31]
NAMES = ["zero", "negative", "float", "half", "bool", "text", "none", "nan", "inf", "huge", "over"]


class World:
    """One buffer, its clock, and its Redis when it has one."""

    def __init__(self, kind: str, **changed) -> None:
        self.clock = Clock()
        self.redis = None if kind == "memory" else FakeRedis(self.clock, decode=kind == "redis")
        given = dict(keys=room_keys(**changed.pop("keys", {})), limits=limits(**changed), clock=self.clock)
        self.buf = (InMemoryRoomBuffer(**given) if self.redis is None
                    else RedisRoomBuffer(self.redis, **given))


@pytest.fixture(params=["memory", "redis", "redis-bytes"])
def world(request):
    return lambda **changed: World(request.param, **changed)


def ids(lines) -> list:
    return [line.message_id for line in lines]


# ── the limits ────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("value", NOT_WHOLE, ids=NAMES)
@pytest.mark.parametrize("name", list(LIMITS.__dataclass_fields__))
def test_every_limit_is_a_whole_number_of_at_least_one(name, value):
    with pytest.raises(ValueError, match=name) as refusal:
        limits(**{name: value})
    assert len(str(refusal.value)) < 100


def test_no_limit_has_a_default():
    with pytest.raises(TypeError):
        RoomLimits()
    with pytest.raises(TypeError):
        InMemoryRoomBuffer(keys=room_keys())
    with pytest.raises(TypeError):
        RedisRoomBuffer(None, limits=LIMITS)


def test_the_least_and_the_most_a_limit_may_be():
    assert limits(lines=1).lines == 1 and limits(lines=_numbers.MOST).lines == 2 ** 31 - 1


@pytest.mark.parametrize("value", [None, "1", True, float("nan"), float("-inf"), HUGE],
                         ids=["none", "text", "bool", "nan", "inf", "huge"])
def test_what_is_not_a_number_is_refused_as_one(value):
    assert _numbers.finite(value) is None
    with pytest.raises(ValueError, match="days"):
        _numbers.positive(value, "days")


def test_a_positive_number_is_above_zero():
    assert _numbers.positive(0.5, "days") == 0.5 and _numbers.finite(-2) == -2.0
    for none in (0, -1):
        with pytest.raises(ValueError):
            _numbers.positive(none, "days")


# ── one line ──────────────────────────────────────────────────────────────────────────────────────

def test_the_text_of_a_line():
    def said(text, kind=None, **more):
        return line_text(SimpleNamespace(text=text, kind=kind), **{"mask": None, "max_chars": None, **more})

    assert said("  hello ") == "hello"
    assert said("", MessageKind.IMAGE) == "[image]" and said(None, "AUDIO") == "[audio]"
    assert said("", MessageKind.TEXT) == "" and said("a caption", MessageKind.VIDEO) == "a caption"
    assert said("", "sticker", placeholders={"sticker": "(s)"}) == "(s)"
    assert said("pin 12345", mask=lambda t: t.replace("12345", "*"), max_chars=6) == "pin *"
    assert said("abcdef", max_chars=3) == "abc"
    for bad in (0, -1, 1.5, True):
        with pytest.raises(ValueError):
            said("abc", max_chars=bad)
    with pytest.raises(TypeError):
        line_text(SimpleNamespace(text="x"), max_chars=5)


def test_a_line_does_not_print_what_it_holds():
    shown = repr(member("m-77", "ana-77", "the secret text"))
    assert shown == "RoomLine(from_bot=False, chars=15)" and repr(bot("9")) == "RoomLine(from_bot=True, chars=6)"


def test_both_buffers_are_the_contract():
    assert isinstance(World("memory").buf, RoomBuffer) and isinstance(World("redis").buf, RoomBuffer)


# ── append and recent ─────────────────────────────────────────────────────────────────────────────

async def test_the_newest_lines_stay_oldest_first(world):
    buf = world().buf
    for i in range(8):
        assert await buf.append(*HERE, member(f"m{i}", "ana"))
    assert ids(await buf.recent(*HERE)) == ["m3", "m4", "m5", "m6", "m7"]
    assert ids(await buf.recent(*HERE, limit=2)) == ["m6", "m7"] and ids(await buf.recent(*HERE, limit=1)) == ["m7"]
    assert ids(await buf.recent(*HERE, limit=99)) == ["m3", "m4", "m5", "m6", "m7"]
    assert await buf.recent(*HERE, limit=0) == [] == await buf.recent(*HERE, limit=-3)


async def test_a_line_comes_back_as_it_went(world):
    buf = world().buf
    sent = bot("9", "10", answered="ana", text="olá · 漢")
    said = RoomLine("m", "ana", "Ána", "oi", 5.5)
    await buf.append(*HERE, sent)
    await buf.append(*HERE, said)
    assert await buf.recent(*HERE) == [sent, said]


async def test_a_message_is_kept_once_and_so_is_every_chunk_of_a_reply(world):
    buf = world().buf
    assert await buf.append(*HERE, bot("9", "10", ""))
    assert not await buf.append(*HERE, bot("9"))
    assert not await buf.append(*HERE, bot("10"))
    assert await buf.append(*HERE, member("m", "ana")) and not await buf.append(*HERE, member("m", "bia"))
    assert len(await buf.recent(*HERE)) == 2


async def test_a_claim_with_no_line_is_the_same_claim(world):
    w = world()
    assert await w.buf.claim(*HERE, "m1") is True and await w.buf.claim(*HERE, "m1") is False
    assert not await w.buf.append(*HERE, member("m1", "ana")) and await w.buf.recent(*HERE) == []
    assert await w.buf.append(*HERE, member("m2", "ana")) and not await w.buf.claim(*HERE, "m2")
    for other in (("globex", *HERE[1:]), ("acme", "whatsapp", "r1"), ("acme", "telegram", "r2")):
        assert await w.buf.claim(*other, "m1")
    await w.buf.purge_author("acme", "ana")
    await w.buf.purge_room("acme", "r1")
    assert not await w.buf.claim(*HERE, "m2")
    w.clock.now += LIMITS.lines_ttl_s
    assert await w.buf.claim(*HERE, "m1")


async def test_the_text_is_cut_at_the_buffers_ceiling(world):
    buf = world(line_chars=4).buf
    await buf.append(*HERE, member("m", "ana", "abcdef"))
    await buf.append(*HERE, member("n", "ana", "abcd"))
    assert [line.text for line in await buf.recent(*HERE)] == ["abcd", "abcd"]


@pytest.mark.parametrize("ts", [float("nan"), float("inf"), None, "1", HUGE],
                         ids=["nan", "inf", "none", "text", "huge"])
async def test_a_line_with_no_time_is_refused_before_its_id_is_taken(world, ts):
    buf = world().buf
    with pytest.raises(ValueError, match="time"):
        await buf.append(*HERE, member("m", "ana", ts=ts))
    assert await buf.append(*HERE, member("m", "ana"))


async def test_a_silent_room_forgets_and_a_talking_one_does_not(world):
    w = world()
    await w.buf.append(*HERE, member("m1", "ana"))
    w.clock.now += LIMITS.lines_ttl_s - 1
    await w.buf.append(*HERE, member("m2", "ana"))
    w.clock.now += LIMITS.lines_ttl_s - 1
    assert ids(await w.buf.recent(*HERE)) == ["m1", "m2"]
    assert await w.buf.append(*HERE, member("m1", "ana"))        # its claim ran out: it is a new line
    w.clock.now += LIMITS.lines_ttl_s
    assert await w.buf.append(*HERE, member("m1", "ana"))        # to the second
    assert ids(await w.buf.recent(*HERE)) == ["m1"]


async def test_a_blank_id_among_the_chunks_claims_nothing(world):
    buf = world().buf
    for i in ("1", "2"):
        assert await buf.append(*HERE, RoomLine(f"bot:{i}", "", "h", "x", 1.0, from_bot=True, bot_ids=("", f"bot:{i}")))
    await buf.append(*HERE, bot(""))
    assert await buf.is_bot_message(*HERE, "") is False


async def test_a_stored_line_nobody_can_read_is_skipped():
    w = World("redis")
    await w.buf.append(*HERE, member("m", "ana"))
    (key,) = [k for k in w.redis.keys() if ":id:" not in k]
    w.redis.data[key] = ["{broken", "[1]", "7", '{"text": "no id"}', '{"message_id": "a", "ts": "x"}',
                         '{"message_id": "b", "ts": 1, "bot_ids": 3}', *w.redis.data[key],
                         '{"message_id": "d", "ts": 1, "bot_ids": null}',
                         '{"message_id": "c", "ts": 1, "from_bot": "true", "text": "' + "z" * 99 + '"}']
    kept = await w.buf.recent(*HERE, limit=50)
    assert ids(kept) == ["m", "d", "c"] and [line.from_bot for line in kept] == [False] * 3
    assert kept[1].bot_ids == () and len(kept[2].text) == LIMITS.line_chars


# ── a client that dies half way ───────────────────────────────────────────────────────────────────

SOMETHING_WRITTEN = {
    "append": lambda buf: buf.append(*HERE, member("m9", "ana", "the text")),
    "append of the bot's": lambda buf: buf.append(*HERE, bot("9", "10", answered="ana")),
    "off-topic": lambda buf: buf.note_offtopic(*HERE, "ana"),
    "off-topic in private": lambda buf: buf.note_dm_offtopic("acme", "telegram", "ana"),
    "slot": lambda buf: buf.put_slot("riddle", *HERE, "ana", "the text", ttl_s=5),
    "purge": lambda buf: buf.purge_author("acme", "bia")}


@pytest.mark.parametrize("before", ["empty", "used"])
@pytest.mark.parametrize("act", list(SOMETHING_WRITTEN))
async def test_no_command_that_fails_leaves_a_key_without_a_ttl(act, before):
    """The connection breaks before the first command, then before the second, and so on until it does not
    break: whatever was reached, every key that is there has an end."""
    broke = 0
    for commands in range(99):
        w = World("redis")
        if before == "used":
            for line in (member("m1", "ana"), member("m2", "bia"), bot("1", answered="bia")):
                await w.buf.append(*HERE, line)
            for _ in range(LIMITS.offtopic_hits - 1):
                await w.buf.note_offtopic(*HERE, "ana")
                await w.buf.note_dm_offtopic("acme", "telegram", "ana")
        w.redis.breaks_after = commands
        try:
            await SOMETHING_WRITTEN[act](w.buf)
            reached_the_end = True
        except ConnectionError:
            reached_the_end, broke = False, broke + 1
        assert [k for k in w.redis.keys() if w.redis.ttl(k) == -1] == [], commands
        if reached_the_end:
            break
    assert reached_the_end and broke >= 1


async def test_a_line_and_its_ids_are_written_together_or_not_at_all():
    for commands in range(99):
        w = World("redis")
        w.redis.breaks_after = commands
        try:
            await w.buf.append(*HERE, bot("9", answered="ana"))
        except ConnectionError:
            w.redis.breaks_after = None
            said = [line.message_id for line in await w.buf.recent(*HERE)]
            assert said == ["bot:9"] * await w.buf.is_bot_message(*HERE, "9"), commands
            assert not await w.buf.append(*HERE, bot("9", answered="ana")) or said == []
            continue
        break
    assert commands > 5


async def test_the_writer_refuses_a_key_with_no_end():
    w = World("redis")
    for never in (0, -1, None, True, 1.5):
        with pytest.raises(ValueError, match="ttl_s"):
            await w.buf._store(("room:acme:telegram:r1", 5, [("rpush", "x")]), ("other", never, [("rpush", "x")]))
    assert w.redis.log == [] and w.redis.keys() == []


# ── the bot's own ids ─────────────────────────────────────────────────────────────────────────────

async def test_the_bots_ids_outlive_its_lines(world):
    w = world()
    await w.buf.append(*HERE, bot("9", "10"))
    w.clock.now += LIMITS.lines_ttl_s + 1
    assert await w.buf.recent(*HERE) == []
    assert await w.buf.is_bot_message(*HERE, "9") and await w.buf.is_bot_message(*HERE, "10")
    assert not await w.buf.is_bot_message(*HERE, "11") and not await w.buf.is_bot_message(*HERE, "")
    w.clock.now += LIMITS.bot_ids_ttl_s - LIMITS.lines_ttl_s - 1
    assert not await w.buf.is_bot_message(*HERE, "9")


async def test_each_id_lives_from_its_own_send(world):
    w = world()
    await w.buf.append(*HERE, bot("1"))
    w.clock.now += LIMITS.bot_ids_ttl_s - 1
    await w.buf.append(*HERE, bot("2"))
    w.clock.now += 1
    assert not await w.buf.is_bot_message(*HERE, "1") and await w.buf.is_bot_message(*HERE, "2")
    await w.buf.append(*HERE, bot("3"))
    assert await w.buf.is_bot_message(*HERE, "2")
    if w.redis is not None:
        assert sorted(w.redis.data["room_botids:acme:telegram:r1"]) == ["bot:2", "bot:3"]


async def test_an_id_sent_again_is_as_young_as_its_last_send(world):
    w = world(bot_ids=2)
    for again in ("1", "2", "1", "3"):
        w.clock.now += LIMITS.lines_ttl_s
        assert await w.buf.append(*HERE, bot(again))
    assert [await w.buf.is_bot_message(*HERE, i) for i in ("1", "2", "3")] == [True, False, True]


async def test_a_members_line_never_takes_the_bots_id_with_it(world):
    w = world()
    await w.buf.append(*HERE, bot("9", answered="bia"))
    w.clock.now += LIMITS.lines_ttl_s
    assert await w.buf.append(*HERE, RoomLine("m1", "ana", "Ana", "hi", 1.0, bot_ids=("bot:9",)))
    assert await w.buf.purge_author("acme", "ana") == 1
    assert await w.buf.is_bot_message(*HERE, "9")


async def test_the_ceiling_drops_the_oldest_ids(world):
    w = world()
    for i in range(6):
        w.clock.now += 1
        await w.buf.append(*HERE, bot(str(i)))
    assert [await w.buf.is_bot_message(*HERE, str(i)) for i in range(6)] == [False] * 2 + [True] * 4


@pytest.mark.parametrize("claimed", [False, 1, "true"], ids=lambda v: repr(v))
async def test_a_member_who_forges_an_id_never_passes_as_the_bot(world, claimed):
    buf = world().buf
    await buf.append(*HERE, RoomLine(bot_message_id("9"), "ana", "Ana", "hi", 1.0, from_bot=claimed,
                                     bot_ids=(bot_message_id("8"),)))
    assert not await buf.is_bot_message(*HERE, "9") and not await buf.is_bot_message(*HERE, "8")
    assert not await buf.bot_sent_within(*HERE, 999)


async def test_did_the_bot_just_speak(world):
    w = world()
    assert not await w.buf.bot_sent_within(*HERE, 60)
    await w.buf.append(*HERE, bot("1"))
    await w.buf.append(*HERE, member("m", "ana"))
    w.clock.now += 60
    assert not await w.buf.bot_sent_within(*HERE, 60) and await w.buf.bot_sent_within(*HERE, 60.5)
    w.clock.now += LIMITS.bot_ids_ttl_s - 60                     # an id is forgotten after its time
    assert not await w.buf.bot_sent_within(*HERE, 10 * LIMITS.bot_ids_ttl_s)
    assert await w.buf.bot_sent_within(*HERE, 0) is False
    for unclear in (-1, float("nan"), float("inf"), None, True):
        with pytest.raises(ValueError):
            await w.buf.bot_sent_within(*HERE, unclear)


# ── the pause ─────────────────────────────────────────────────────────────────────────────────────

async def test_the_hit_that_reaches_the_limit_pauses_and_starts_again(world):
    w = world()
    assert [await w.buf.note_offtopic(*HERE, "ana") for _ in range(2)] == [1, 2]
    assert not await w.buf.is_muted(*HERE, "ana")
    assert await w.buf.note_offtopic(*HERE, "ana") == 3
    assert await w.buf.is_muted(*HERE, "ana") and not await w.buf.is_muted(*HERE, "bia")
    assert await w.buf.note_offtopic(*HERE, "ana") == 1
    w.clock.now += LIMITS.mute_ttl_s - 1
    assert await w.buf.is_muted(*HERE, "ana")
    w.clock.now += 1
    assert not await w.buf.is_muted(*HERE, "ana")


async def test_only_what_is_inside_the_window_counts(world):
    w = world()
    await w.buf.note_dm_offtopic("acme", "telegram", "ana")
    w.clock.now += LIMITS.offtopic_window_s - 1
    assert await w.buf.note_dm_offtopic("acme", "telegram", "ana") == 2
    w.clock.now += 1
    assert await w.buf.note_dm_offtopic("acme", "telegram", "ana") == 2
    w.clock.now += LIMITS.offtopic_window_s
    assert await w.buf.note_dm_offtopic("acme", "telegram", "ana") == 1
    assert not await w.buf.is_dm_muted("acme", "telegram", "ana")
    if w.redis is not None:
        assert w.redis.ttl("dm_offtopic:acme:telegram:ana") == LIMITS.offtopic_window_s
    for _ in range(2):
        await w.buf.note_dm_offtopic("acme", "telegram", "ana")
    assert await w.buf.is_dm_muted("acme", "telegram", "ana")
    assert not await w.buf.is_muted("acme", "telegram", "r1", "ana")


# ── the one-shot slot ─────────────────────────────────────────────────────────────────────────────

async def test_a_slot_is_read_once(world):
    w = world()
    await w.buf.put_slot("riddle", *HERE, "ana", "é", ttl_s=10)
    assert await w.buf.take_slot("riddle", *HERE, "bia") is None
    assert await w.buf.take_slot("riddle", *HERE, "ana") == "é"
    assert await w.buf.take_slot("riddle", *HERE, "ana") is None
    await w.buf.put_slot("riddle", *HERE, "ana", "one", ttl_s=10)
    await w.buf.put_slot("riddle", *HERE, "ana", "two", ttl_s=10)
    w.clock.now += 9
    assert await w.buf.take_slot("riddle", *HERE, "ana") == "two"
    await w.buf.put_slot("riddle", *HERE, "ana", "late", ttl_s=10)
    w.clock.now += 10
    assert await w.buf.take_slot("riddle", *HERE, "ana") is None


async def test_what_a_slot_refuses(world):
    buf = world().buf
    await buf.put_slot("riddle", *HERE, "ana", "x" * LIMITS.slot_chars, ttl_s=1)
    with pytest.raises(ValueError, match="65 > 64") as refusal:
        await buf.put_slot("riddle", *HERE, "ana", "s" * 65, ttl_s=1)
    assert "ss" not in str(refusal.value)
    for value in (b"x", None, 5):
        with pytest.raises(ValueError, match="text"):
            await buf.put_slot("riddle", *HERE, "ana", value, ttl_s=1)
    for ttl in NOT_WHOLE:
        with pytest.raises(ValueError, match="ttl_s"):
            await buf.put_slot("riddle", *HERE, "ana", "v", ttl_s=ttl)
    with pytest.raises(ValueError, match="not declared"):
        await buf.put_slot("puzzle", *HERE, "ana", "v", ttl_s=1)
    with pytest.raises(ValueError, match="not declared"):
        await buf.take_slot("puzzle", *HERE, "ana")


# ── the purges ────────────────────────────────────────────────────────────────────────────────────

async def test_a_person_leaves_with_the_answers_to_them(world):
    w = world(lines=9, bot_ids=9)
    for line in (member("m1", "ana"), bot("9", "10", answered="ana"), member("m2", "bia"),
                 bot("11", answered="bia"), bot("12")):
        await w.buf.append(*HERE, line)
    w.clock.now += 100
    assert await w.buf.purge_author("acme", "ana") == 2
    assert ids(await w.buf.recent(*HERE)) == ["m2", "bot:11", "bot:12"]
    assert [await w.buf.is_bot_message(*HERE, i) for i in ("9", "10", "11", "12")] == [False, False, True, True]
    assert await w.buf.purge_author("acme", "ana") == 0
    # The purged message does not come back by a redelivery, and the room keeps the age it had.
    assert not await w.buf.append(*HERE, member("m1", "ana"))
    w.clock.now += LIMITS.lines_ttl_s - 100
    assert await w.buf.recent(*HERE) == []


@pytest.mark.parametrize("left, after", [(100, 100), (0.0004, None), (None, LIMITS.lines_ttl_s)],
                         ids=["some", "under a millisecond", "no ttl"])
async def test_what_a_purge_writes_again_always_has_an_end(left, after):
    """A list about to end ends; one that never would, whoever wrote it, takes the room's own TTL."""
    w = World("redis")
    for line in (member("m1", "ana"), member("m2", "bia")):
        await w.buf.append(*HERE, line)
    key = room_keys().lines(*HERE)
    del w.redis.ends[key]
    if left is not None:
        w.redis.ends[key] = w.clock.now + left
    assert await w.buf.purge_author("acme", "ana") == 1
    assert ids(await w.buf.recent(*HERE)) == ([] if after is None else ["m2"])
    assert w.redis.ttl(key) == (-1 if after is None else after) and (key in w.redis.keys()) is (after is not None)


def test_the_purge_script_pushes_nothing_that_has_no_end():
    """The order of its writes, in its own text (the integration file runs it): the TTL is decided first, there
    is one push, only under a TTL above zero, and the first one is followed by the expiry."""
    script = buffer._PURGE_AUTHOR
    order = ["'PTTL'", "if ttl < 0 then ttl = tonumber(ARGV[2]) end", "'DEL'", "if ttl > 0 then", "'RPUSH'",
             "if i == 1 then redis.call('PEXPIRE', KEYS[1], ttl) end"]
    assert [script.count(step) for step in order] == [1] * len(order)
    assert sorted(order, key=script.index) == order


async def test_a_numeric_author_is_the_same_person(world):
    buf = world().buf
    await buf.append(*HERE, member("m1", "7"))
    assert await buf.purge_author("acme", 7) == 1


async def test_the_last_line_leaves_nothing_behind(world):
    w = world()
    await w.buf.append(*HERE, bot("9", answered="ana"))
    await w.buf.purge_author("acme", "ana")
    assert await w.buf.recent(*HERE) == [] and not await w.buf.is_bot_message(*HERE, "9")
    if w.redis is not None:
        assert [k for k in w.redis.keys() if ":id:" not in k] == []


async def test_a_purge_takes_the_room_on_every_channel(world):
    buf = world().buf
    for channel in ("telegram", "whatsapp"):
        await buf.append("acme", channel, "r1", member("m", "ana"))
    assert await buf.purge_room("acme", "r1") == 2
    assert await buf.recent("acme", "whatsapp", "r1") == []


@pytest.mark.parametrize("op, named", [("purge_author", ("acme", "ana")), ("purge_room", ("acme", "r1")),
                                       ("purge_tenant", ("acme",))])
async def test_an_expired_line_is_not_counted_as_purged(world, op, named):
    w = world()
    await w.buf.append(*HERE, member("m", "ana"))
    w.clock.now += LIMITS.lines_ttl_s
    assert await getattr(w.buf, op)(*named) == 0


async def test_only_the_tenants_purge_frees_the_claims(world):
    buf = world().buf
    await buf.append(*HERE, member("m", "ana"))
    await buf.append("globex", "telegram", "r1", member("m", "ana"))
    await buf.purge_room("acme", "r1")
    assert not await buf.append(*HERE, member("m", "ana"))
    await buf.purge_tenant("acme")
    assert await buf.append(*HERE, member("m", "ana"))
    assert not await buf.append("globex", "telegram", "r1", member("m", "ana"))


async def test_a_purge_that_fails_is_never_a_smaller_number():
    w = World("redis")
    await w.buf.append(*HERE, member("m", "ana"))
    w.redis.fail = True
    for purge in (w.buf.purge_author("acme", "ana"), w.buf.purge_room("acme", "r1"),
                  w.buf.purge_tenant("acme")):
        with pytest.raises(ConnectionError):
            await purge


@pytest.mark.parametrize("room", ["1", "11", "1:1", "id:1"])
async def test_purging_a_room_leaves_the_rooms_whose_id_begins_or_ends_like_it(world, room):
    buf, rooms = world().buf, ["1", "11", "21", "12", "1:1", "id:1", "1:id:1", "-1", "telegram:1"]
    for r in rooms:
        await buf.append("acme", "telegram", r, member("m", "ana"))
    assert await buf.purge_room("acme", room) == 1
    assert [r for r in rooms if not await buf.recent("acme", "telegram", r)] == [room]


async def test_a_purge_deletes_one_key_at_a_time():
    """The search is a stream: nothing holds every key of a tenant in memory."""
    w = World("redis")
    for i in range(20):
        await w.buf.append("acme", "telegram", f"r{i}", member("m", "ana"))
    w.redis.log.clear()
    await w.buf.purge_tenant("acme")
    assert {len(call) for call in w.redis.log if call[0] == "delete"} == {2}
    assert w.redis.keys() == []


def test_a_stored_line_is_plain_json():
    from dataclasses import asdict

    assert json.loads(json.dumps(asdict(bot("9"))))["bot_ids"] == ["bot:9"]
