"""The room's buffer over a real Redis: the server's own globs, TTLs and script engine, which the unit
suite only imitates. Set ``COGNO_GATEWAY_TEST_REDIS_URL`` to a server for tests; without it, or without
the ``redis`` package, nothing here runs. Every key is under a prefix of this run and is removed at the
end, and nothing else is touched."""

from __future__ import annotations

import os
import uuid

import pytest

from cogno_gateway.rooms.buffer import RedisRoomBuffer, RoomLimits, RoomLine
from cogno_gateway.rooms.keys import PERSON, ROOM, KeyFamily, RoomKeys

URL = os.environ.get("COGNO_GATEWAY_TEST_REDIS_URL", "")
pytestmark = pytest.mark.skipif(not URL, reason="COGNO_GATEWAY_TEST_REDIS_URL is not set")

LIMITS = RoomLimits(lines=5000, lines_ttl_s=300, line_chars=80, bot_ids=9000, bot_ids_ttl_s=600,
                    offtopic_hits=2, offtopic_window_s=60, mute_ttl_s=120, slot_chars=64)


@pytest.fixture(params=[True, False], ids=["text", "bytes"])
async def world(request):
    redis = pytest.importorskip("redis.asyncio")
    client = redis.from_url(URL, decode_responses=request.param)
    base = f"cogno-gateway-test-{uuid.uuid4().hex}"
    keys = RoomKeys(room_prefix=f"{base}:room", private_prefix=f"{base}:dm",
                    families=(KeyFamily(f"{base}:brake", ROOM), KeyFamily(f"{base}:note", PERSON)),
                    slots=("riddle",))
    try:
        yield client, keys, RedisRoomBuffer(client, keys=keys, limits=LIMITS)
    finally:
        async for key in client.scan_iter(match=f"{base}:*"):
            await client.delete(key)
        await client.aclose()


def said(message_id: str, author: str) -> RoomLine:
    return RoomLine(message_id, author, "Somebody", "olá", 1.0)


def answer(message_id: str, *more: str, to: str) -> RoomLine:
    ids = tuple(f"bot:{i}" for i in (message_id, *more))
    return RoomLine(ids[0], "", "helper", "hi", 1.0, from_bot=True, answered=to, bot_ids=ids)


async def test_the_script_takes_one_person_and_keeps_the_ttl(world):
    client, keys, buf = world
    here = ("acme", "telegram", "r1")
    for line in (said("m1", "ana"), answer("9", "10", to="ana"), said("m2", "bia"), answer("11", to="bia")):
        assert await buf.append(*here, line)
    await client.rpush(keys.lines(*here), "{not json")
    await client.expire(keys.lines(*here), 100)
    assert await buf.purge_author("acme", "ana") == 2
    assert [line.message_id for line in await buf.recent(*here)] == ["m2", "bot:11"]
    assert await client.llen(keys.lines(*here)) == 3                       # what nobody can read stays
    assert 0 < await client.ttl(keys.lines(*here)) <= 100
    assert [await buf.is_bot_message(*here, i) for i in ("9", "10", "11")] == [False, False, True]
    assert not await buf.append(*here, said("m1", "ana"))


async def test_a_long_list_is_rewritten_whole(world):
    client, keys, buf = world
    here = ("acme", "telegram", "r1")
    for i in range(3000):
        await buf.append(*here, answer(str(i), to="ana") if i % 2 else said(f"m{i}", "bia"))
    assert await buf.purge_author("acme", "ana") == 1500
    assert await client.llen(keys.lines(*here)) == 1500 and await client.zcard(keys.bot_ids(*here)) == 0


async def test_every_key_has_an_end_and_so_does_a_list_that_had_none(world):
    client, keys, buf = world
    here = ("acme", "telegram", "r1")
    for line in (said("m1", "ana"), said("m2", "bia"), answer("9", to="bia")):
        assert await buf.append(*here, line)
    await buf.note_offtopic(*here, "bia")
    await buf.put_slot("riddle", *here, "bia", "v", ttl_s=60)
    every = {key async for key in client.scan_iter(match=f"{keys.prefixes()[0].rpartition(':')[0]}:*")}
    assert len(every) == 7 and all([await client.ttl(key) > 0 for key in every])
    await client.persist(keys.lines(*here))
    assert await buf.purge_author("acme", "ana") == 1
    assert 0 < await client.ttl(keys.lines(*here)) <= LIMITS.lines_ttl_s
    assert await client.llen(keys.lines(*here)) == 2


async def test_an_id_that_is_a_pattern_reaches_only_itself(world):
    client, keys, buf = world
    for tenant in ("acme", "ac*", "ac?e", "a[c]me", "acme:telegram"):
        for room in ("r1", "*", "r[1]", "telegram:r1"):
            await buf.append(tenant, "telegram", room, said("m", "ana"))
            await buf.put_slot("riddle", tenant, "telegram", room, "ana", "v", ttl_s=60)
            await client.set(keys.family_key(keys.foreign_families[0].prefix, tenant, "telegram", room), "1")
    assert await buf.purge_room("ac*", "*") == 1
    assert len(await buf.recent("ac*", "telegram", "r1")) == 1 == len(await buf.recent("acme", "telegram", "*"))
    assert await buf.take_slot("riddle", "ac*", "telegram", "*", "ana") is None
    assert await buf.take_slot("riddle", "acme", "telegram", "*", "ana") == "v"
    assert await buf.purge_tenant("ac*") == 3 and await buf.purge_tenant("acme") == 4
    assert len(await buf.recent("acme:telegram", "telegram", "r1")) == 1
    assert await client.exists(keys.family_key(keys.foreign_families[0].prefix, "ac?e", "telegram", "r1"))


async def test_the_pause_and_its_end(world):
    client, keys, buf = world
    here = ("acme", "telegram", "r1", "ana")
    assert [await buf.note_offtopic(*here) for _ in range(2)] == [1, 2]
    assert await buf.is_muted(*here) and 0 < await client.ttl(keys.mute(*here)) <= LIMITS.mute_ttl_s
    assert not await client.exists(keys.offtopic(*here))
    assert await buf.note_dm_offtopic("acme", "telegram", "ana") == 1
    assert await buf.purge_author("acme", "ana") == 0
    assert not await buf.is_muted(*here) and not await client.exists(keys.dm_offtopic("acme", "telegram", "ana"))
