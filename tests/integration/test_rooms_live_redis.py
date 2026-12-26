"""The brakes of a room over a real Redis: its own ``SET NX``, ``SET … GET`` and ``MULTI``, which the unit suite
only imitates. Set ``COGNO_GATEWAY_TEST_REDIS_URL`` to a server for tests; without it, or without the ``redis``
package, nothing here runs. Every key is under a prefix of this run and is removed at the end, and nothing
else is touched."""

from __future__ import annotations

import asyncio
import uuid
from os import environ

import pytest

from cogno_gateway.rooms.keys import RoomKeys
from cogno_gateway.rooms.live.brakes import Brakes, LiveFamilies, RedisMarks
from cogno_gateway.rooms.live.limits import LiveLimits

URL = environ.get("COGNO_GATEWAY_TEST_REDIS_URL", "")
pytestmark = pytest.mark.skipif(not URL, reason="COGNO_GATEWAY_TEST_REDIS_URL is not set")

LIMITS = LiveLimits(daily_cap=5, hourly_cap=3, interval_s=120, min_chars=8, window_s=400, lively_lines=3,
                    lively_people=2, open_question_from_s=120, open_question_until_s=2400, spoke_s=200,
                    team_quiet_s=210, hush_s=220, sad_s=230, turn_limit_s=30.0, cancel_grace_s=4.0,
                    clock_skew_s=5.0)
HERE, THERE = ("club", "telegram", "r1"), ("rival", "telegram", "r1")


@pytest.fixture(params=[True, False], ids=["text", "bytes"])
async def world(request):
    redis = pytest.importorskip("redis.asyncio")
    client = redis.from_url(URL, decode_responses=request.param)
    base = f"cogno-gateway-test-{uuid.uuid4().hex}"
    families = LiveFamilies.under(base)
    keys = RoomKeys(room_prefix=base, private_prefix=f"{base}-dm", families=families.table())
    try:
        yield client, keys, families, Brakes(RedisMarks(client), keys=keys, families=families, limits=LIMITS)
    finally:
        async for key in client.scan_iter(match=f"{base}*"):
            await client.delete(key)
        await client.aclose()


async def test_every_mark_is_written_with_its_end(world):
    client, keys, families, brakes = world
    assert await brakes.note_team(HERE) and await brakes.note_hush(HERE) and await brakes.note_sad(HERE)
    assert await brakes.take_slot(HERE, follow_up=False) == ("granted", 1)
    assert await brakes.claim_speech(HERE, before="") == "claimed"
    spans = {"team": 210, "hush": 220, "sad": 230, "spoke": 200, "interval": 120, "day": 86400, "hour": 3600}
    for name, span in spans.items():
        assert span - 60 < await client.ttl(keys.family_key(getattr(families, name), *HERE)) <= span, name
    assert [await brakes.team_active(HERE), await brakes.hushed(HERE), await brakes.sad(HERE)] == [True] * 3
    assert [await brakes.team_active(THERE), await brakes.hushed(THERE), await brakes.sad(THERE)] == [False] * 3


async def test_many_at_once_get_no_more_than_the_caps(world):
    _client, _keys, _families, brakes = world
    said = await asyncio.gather(*(brakes.take_slot(HERE, follow_up=True) for _ in range(20)))
    assert sorted(attempt for _reason, attempt in said) == list(range(1, 21))
    assert sum(reason == "granted" for reason, _attempt in said) == 3
    assert (await brakes.take_slot(THERE, follow_up=False))[0] == "granted"
    assert (await brakes.take_slot(THERE, follow_up=False))[0] == "interval"


async def test_the_word_is_claimed_by_one(world):
    _client, _keys, _families, brakes = world
    said = await asyncio.gather(*(brakes.claim_speech(HERE, before="") for _ in range(20)))
    assert sorted(said) == ["claimed"] + ["taken"] * 19
    assert await brakes.name_line(HERE, "bot:9") and await brakes.spoke(HERE) == "bot:9"
    assert await brakes.claim_speech(HERE, before="bot:8") == "taken" and await brakes.spoke(THERE) == ""
