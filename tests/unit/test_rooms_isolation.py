"""The cross matrix: tenant × room × operation, over both buffers. Whatever is read, counted or deleted
through one cell's ids leaves every other cell exactly as it was. The ids are chosen to look like each
other once they are joined, and to be patterns."""

from __future__ import annotations

import itertools

import pytest

from cogno_gateway.rooms.buffer import InMemoryRoomBuffer, RedisRoomBuffer
from cogno_gateway.rooms.keys import RoomKeyError

from tests.unit.rooms_fakes import LIMITS, Clock, FakeRedis, bot, member, room_keys

CHANNEL = "telegram"
TENANTS = ["acme", "acme:telegram", "acme%3Atelegram", "ac*"]
ROOMS = ["r1", "telegram:r1", "r1:id:9", "*", "acme"]
CELLS = list(itertools.product(TENANTS, ROOMS))
PEOPLE = ["ana", "r1", "*"]


@pytest.fixture(params=["memory", "redis", "redis-bytes"])
def buffers(request):
    """A maker of buffers, each with nothing in it."""
    def make():
        clock = Clock()
        keys = room_keys()
        if request.param == "memory":
            return InMemoryRoomBuffer(keys=keys, limits=LIMITS, clock=clock)
        redis = FakeRedis(clock, decode=request.param == "redis")
        return RedisRoomBuffer(redis, keys=keys, limits=LIMITS, clock=clock)
    return make


async def _fill(buf, tenant, room) -> None:
    """Everything the buffer can keep about a room, for every person, and their private chat."""
    for person in PEOPLE:
        await buf.append(tenant, CHANNEL, room, member(f"m-{person}", person))
        await buf.append(tenant, CHANNEL, room, bot(f"b-{person}", answered=person))
        await buf.put_slot("riddle", tenant, CHANNEL, room, person, f"{tenant}|{room}|{person}", ttl_s=99)
        for _ in range(LIMITS.offtopic_hits):
            await buf.note_offtopic(tenant, CHANNEL, room, person)
            await buf.note_dm_offtopic(tenant, CHANNEL, person)


async def _seen(buf, tenant, room, person) -> dict:
    """What every reading door answers for one cell. Reading changes nothing (a slot is put back)."""
    slot = await buf.take_slot("riddle", tenant, CHANNEL, room, person)
    if slot is not None:
        await buf.put_slot("riddle", tenant, CHANNEL, room, person, slot, ttl_s=99)
    return {"lines": [ln.message_id for ln in await buf.recent(tenant, CHANNEL, room)
                      if person in (ln.author_id, ln.answered)],
            "bot id": await buf.is_bot_message(tenant, CHANNEL, room, f"b-{person}"),
            "bot spoke": await buf.bot_sent_within(tenant, CHANNEL, room, 60),
            "muted": await buf.is_muted(tenant, CHANNEL, room, person),
            "muted in private": await buf.is_dm_muted(tenant, CHANNEL, person),
            "slot": slot}


NOTHING = {"lines": [], "bot id": False, "bot spoke": False, "muted": False, "muted in private": False,
           "slot": None}


async def _world(buf) -> dict:
    return {(t, r, p): await _seen(buf, t, r, p) for t, r in CELLS for p in PEOPLE}


async def test_what_one_cell_keeps_no_other_cell_reads_or_counts(buffers):
    for tenant, room in CELLS:
        buf = buffers()
        await _fill(buf, tenant, room)
        for (t, r, p), seen in (await _world(buf)).items():
            if (t, r) == (tenant, room):
                assert seen["slot"] == f"{t}|{r}|{p}" and seen["muted"] and seen["muted in private"]
                assert seen["bot id"] and seen["bot spoke"] and seen["lines"]
            elif t == tenant:                                 # the private chat is the tenant's, not a room's
                assert seen == {**NOTHING, "muted in private": True}
            else:
                assert seen == NOTHING, (tenant, room, t, r, p)


async def test_a_counter_never_adds_up_across_cells(buffers):
    buf = buffers()
    for t, r in CELLS:
        for p in PEOPLE:
            assert await buf.note_offtopic(t, CHANNEL, r, p) == 1
    for t in TENANTS:
        for p in PEOPLE:
            assert await buf.note_dm_offtopic(t, CHANNEL, p) == 1


async def _full(buffers):
    buf = buffers()
    for t, r in CELLS:
        await _fill(buf, t, r)
    return buf, await _world(buf)


@pytest.mark.parametrize("tenant", TENANTS)
async def test_purging_a_tenant_leaves_every_other_tenant_as_it_was(buffers, tenant):
    buf, before = await _full(buffers)
    assert await buf.purge_tenant(tenant) == LIMITS.lines * len(ROOMS)
    for cell, seen in (await _world(buf)).items():
        assert seen == (NOTHING if cell[0] == tenant else before[cell]), cell


@pytest.mark.parametrize("room", ROOMS)
@pytest.mark.parametrize("tenant", TENANTS)
async def test_purging_a_room_leaves_every_other_room_as_it_was(buffers, tenant, room):
    buf, before = await _full(buffers)
    assert await buf.purge_room(tenant, room) == LIMITS.lines
    for cell, seen in (await _world(buf)).items():
        gone = cell[:2] == (tenant, room)
        assert seen == ({**NOTHING, "muted in private": True} if gone else before[cell]), cell


@pytest.mark.parametrize("person", PEOPLE)
@pytest.mark.parametrize("tenant", TENANTS)
async def test_purging_a_person_leaves_everybody_else_as_they_were(buffers, tenant, person):
    buf, before = await _full(buffers)
    theirs = sum(len(seen["lines"]) for (t, _r, p), seen in before.items() if (t, p) == (tenant, person))
    assert await buf.purge_author(tenant, person) == theirs > 0
    for cell, seen in (await _world(buf)).items():
        if (cell[0], cell[2]) == (tenant, person):
            assert seen == {**NOTHING, "bot spoke": True}, cell  # the answers to the others are still there
        else:
            assert seen == before[cell], cell


async def test_what_is_written_beside_the_buffer_goes_with_its_own_tenant_room_and_person():
    clock, keys = Clock(), room_keys()
    cells = list(itertools.product(TENANTS, ROOMS, PEOPLE))

    def fresh():
        redis = FakeRedis(clock)
        for t, r, p in cells:
            for key in (keys.family_key("room_brake", t, CHANNEL, r),
                        keys.family_key("dm_note", t, CHANNEL, "seen", p),
                        keys.family_key("due_index", t, CHANNEL)):
                redis.data[key] = "1"
        return redis, RedisRoomBuffer(redis, keys=keys, limits=LIMITS, clock=clock)

    for t, r, p in cells:
        redis, buf = fresh()
        everything = set(redis.keys())
        await buf.purge_room(t, r)
        assert everything - set(redis.keys()) == {keys.family_key("room_brake", t, CHANNEL, r)}
        redis, buf = fresh()
        await buf.purge_author(t, p)
        assert everything - set(redis.keys()) == {keys.family_key("dm_note", t, CHANNEL, "seen", p)}
        redis, buf = fresh()
        await buf.purge_tenant(t)
        assert not [k for k in redis.keys() if k.split(":")[1] == keys.lines(t, "x", "r").split(":")[1]]
        assert len(everything - set(redis.keys())) == len(ROOMS) + len(PEOPLE) + 1


async def test_a_key_the_search_returns_by_mistake_is_not_deleted():
    """The pattern only narrows: a server, or a client, that ignores it changes nothing."""
    clock, keys = Clock(), room_keys()

    class Loose(FakeRedis):
        async def scan_iter(self, match):
            for key in self.keys():
                yield key

    redis = Loose(clock)
    buf = RedisRoomBuffer(redis, keys=keys, limits=LIMITS, clock=clock)
    for t, r in (("acme", "r1"), ("acme", "r2"), ("globex", "r1")):
        await _fill(buf, t, r)
    before = set(redis.keys())
    await buf.purge_author("acme", "ana")
    await buf.purge_room("acme", "r1")
    assert {k for k in before if ":globex:" in k} == {k for k in redis.keys() if ":globex:" in k}
    assert len(await buf.recent("acme", CHANNEL, "r2")) == LIMITS.lines - 1
    assert len(await buf.recent("globex", CHANNEL, "r1")) == LIMITS.lines


@pytest.mark.parametrize("at", [0, 1, 2], ids=["tenant", "channel", "room"])
async def test_no_door_opens_without_a_tenant_a_channel_and_a_room(buffers, at):
    buf = buffers()
    await _fill(buf, "acme", "r1")
    where = ["acme", CHANNEL, "r1"]
    where[at] = ""
    for door in (lambda: buf.append(*where, member("m", "ana")), lambda: buf.recent(*where),
                 lambda: buf.recent(*where, limit=0), lambda: buf.is_bot_message(*where, ""),
                 lambda: buf.bot_sent_within(*where, 5), lambda: buf.note_offtopic(*where, "ana"),
                 lambda: buf.is_muted(*where, "ana"), lambda: buf.take_slot("riddle", *where, "ana"),
                 lambda: buf.put_slot("riddle", *where, "ana", "v", ttl_s=5)):
        with pytest.raises(RoomKeyError):
            await door()


async def test_no_purge_or_private_door_opens_for_nobody(buffers):
    buf = buffers()
    await _fill(buf, "acme", "r1")
    for door in (lambda: buf.purge_tenant(""), lambda: buf.purge_room("", "r1"),
                 lambda: buf.purge_room("acme", ""), lambda: buf.purge_author("", "ana"),
                 lambda: buf.purge_author("acme", ""), lambda: buf.note_dm_offtopic("", CHANNEL, "ana"),
                 lambda: buf.note_dm_offtopic("acme", CHANNEL, ""), lambda: buf.is_dm_muted("acme", CHANNEL, ""),
                 lambda: buf.is_dm_muted("", CHANNEL, "ana"), lambda: buf.is_muted("acme", CHANNEL, "r1", "")):
        with pytest.raises(RoomKeyError):
            await door()
    assert len(await buf.recent("acme", CHANNEL, "r1")) == LIMITS.lines
