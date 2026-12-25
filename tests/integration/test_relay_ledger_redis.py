"""The scripts of the send ledger on a real Redis, next to the double the unit suite reads them through. Set
``COGNO_GATEWAY_TEST_REDIS_URL`` to a server for tests; without it, or without the ``redis`` package, nothing here
runs. Every key is of a family of this run and is removed at the end, and nothing else is touched."""

from __future__ import annotations

import os
import random
import uuid

import pytest

from cogno_gateway.relay.send_ledger import LedgerFamilies, LedgerSettings, PauseState, SendLedger
from tests.unit.relay_doubles import FakeRedis

URL = os.environ.get("COGNO_GATEWAY_TEST_REDIS_URL", "")
pytestmark = pytest.mark.skipif(not URL, reason="COGNO_GATEWAY_TEST_REDIS_URL is not set")

NOW = 1000.0
SETTINGS = LedgerSettings(sent_id_s=900, sending_s=800, pause_s=700, lines_s=950, lines_max=3, line_chars=10,
                          held_s=600, held_max=2, held_chars=12, retry_s=25)
HERE = ("acme", "whatsapp", "person-9")


@pytest.fixture(params=[True, False], ids=["text", "bytes"])
async def world(request):
    redis = pytest.importorskip("redis.asyncio")
    client = redis.from_url(URL, decode_responses=request.param)
    base = f"t{uuid.uuid4().hex[:20]}"
    families = LedgerFamilies(*(f"{base}_{name}" for name in ("sent", "pause", "lines", "held", "due")))

    def ledger_over(store):
        return SendLedger(store, SETTINGS, canonical=lambda channel, conv: conv, families=families,
                          clock=lambda: NOW)
    try:
        yield client, FakeRedis(), base, ledger_over
    finally:
        async for key in client.scan_iter(match=f"{base}_*"):
            await client.delete(key)
        await client.aclose()


async def test_the_scripts_answer_what_the_double_answers(world):
    """The calls in any order, and after each one every key has an end. A key that expires is one that is deleted
    here: nothing waits for a clock, and every time to live is longer than the run."""
    client, double, base, ledger_over = world
    real, fake, chance, answered = ledger_over(client), ledger_over(double), random.Random(7), set()
    calls = {
        "started": lambda x, w, m, yes: x.send_started(*w),
        "named": lambda x, w, m, yes: x.send_named(*w, [m or "m9", "m4"], counted=yes),
        "unnamed": lambda x, w, m, yes: x.send_unnamed(*w, counted=yes),
        "whose": lambda x, w, m, yes: x.classify(*w, m),
        "team": lambda x, w, m, yes: x.record_team_message(*w, line=f"line {m} olá", message_id=m,
                                                           pause_s=600 if yes else None),
        "paused": lambda x, w, m, yes: x.pause_state(*w),
        "hold": lambda x, w, m, yes: x.hold(*w, line=f"held {m}", now=NOW),
        "claim": lambda x, w, m, yes: x.claim(*w, now=NOW, ignore_pause=yes),
        "due": lambda x, w, m, yes: x.due_conversations(*w[:2], now=NOW + 25),
        "lines": lambda x, w, m, yes: x.team_lines(*w),
        "drop": lambda x, w, m, yes: x.drop_held(*w),
    }
    for step in range(1500):
        where = (chance.choice(("acme", "globex")), "whatsapp", chance.choice(("person-7", "person-9")))
        given = (where, chance.choice(("m1", "m2", "m3", "")), chance.random() < 0.3)
        name = chance.choice([*calls, "expires"])
        if name == "expires":
            key = chance.choice([real.pause_key(*where), real.held_key(*where), real.due_key(*where[:2]),
                                 real.sending_key(*where), real.failed_key(*where)])
            await client.delete(key)
            double.values.pop(key, None)
            double.ends.pop(key, None)
            continue
        got, wanted = await calls[name](real, *given), await calls[name](fake, *given)
        assert got == wanted, (step, name)
        answered.add((name, str(got)))
        assert not [key async for key in client.scan_iter(match=f"{base}_*") if await client.ttl(key) < 1], name
    assert {name for name, _ in answered} == set(calls) and "unknown" not in "".join(a for _, a in answered).lower()


async def test_a_sweep_under_a_pause_makes_no_index(world):
    client, _, _, ledger_over = world
    ledger = ledger_over(client)
    await ledger.record_team_message(*HERE, line="x", message_id="m1")
    assert await ledger.pause_state(*HERE) is PauseState.PAUSED
    assert (await ledger.claim(*HERE, now=NOW)).known and not await client.exists(ledger.due_key(*HERE[:2]))
    await ledger.hold(*HERE, line="hi", now=NOW)
    assert (await ledger.claim(*HERE, now=NOW)).lines == ()
    assert await ledger.due_conversations(*HERE[:2], now=NOW + 24) == []
    assert await ledger.due_conversations(*HERE[:2], now=NOW + 25) == ["person-9"]
    assert 0 < await client.ttl(ledger.due_key(*HERE[:2])) <= SETTINGS.held_s
