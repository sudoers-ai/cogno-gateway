"""A file behind a link: who may fetch it, for how long, how many times, and when it is erased."""

from datetime import datetime, timedelta, timezone

import pytest

from cogno_gateway.relay.media import (Claim, FetchPolicy, InMemoryOutboundMediaStore, MediaRecord, decide,
                                       new_token, token_digest)

NOW = datetime(2031, 5, 4, 10, 0, tzinfo=timezone.utc)
POLICY = FetchPolicy(ttl_minutes=20, max_fetches=2)


def made(minutes_ago=0.0, fetches=0, token="tok", **more):
    return MediaRecord(token=token, tenant_id=more.pop("tenant_id", "acme"), filename="list.pdf",
                       mime="application/pdf", content=b"bytes",
                       created_at=more.pop("created_at", NOW - timedelta(minutes=minutes_ago)),
                       fetches=fetches)


def verdict(record):
    claim = decide(record, now=NOW, policy=POLICY)
    assert (claim.record is None) is (not claim.ok)
    return "ok" if claim.ok else claim.reason


def test_a_fresh_file_is_served_and_the_edges_are_not():
    assert verdict(made()) == "ok"
    assert verdict(made(19.99, 1)) == "ok"
    assert verdict(None) == "unknown"
    assert verdict(made(20)) == "expired"                      # the window is up to it, not with it
    assert verdict(made(20, 99)) == "expired"                  # an old link never spends a fetch
    assert verdict(made(0, 2)) == "exhausted"
    assert verdict(made(0, POLICY.staged_fetches)) == "exhausted"


def test_what_cannot_be_read_is_refused():
    assert verdict(made(created_at=datetime(2031, 5, 4, 10))) == "unreadable"       # no timezone
    assert verdict(made(-19)) == "ok"                                               # a clock a little ahead
    assert verdict(made(-20)) == "ok" and verdict(made(-21)) == "unreadable"
    for fetches in (True, -1, None, "0", float("nan")):
        assert verdict(made(fetches=fetches)) == "unreadable"


def test_a_refusal_cannot_carry_the_file():
    with pytest.raises(ValueError):
        Claim(ok=False, record=made(), reason="expired")


def test_a_policy_is_two_whole_numbers_above_zero():
    assert FetchPolicy(1, 1).staged_fetches == 1 and FetchPolicy(366 * 24 * 60, 10 ** 6).max_fetches == 10 ** 6
    for bad in (dict(ttl_minutes=0, max_fetches=1), dict(ttl_minutes=1, max_fetches=0),
                dict(ttl_minutes=-1, max_fetches=1), dict(ttl_minutes=True, max_fetches=1),
                dict(ttl_minutes=1.5, max_fetches=1), dict(ttl_minutes=1, max_fetches=float("inf")),
                dict(ttl_minutes=366 * 24 * 60 + 1, max_fetches=1),
                dict(ttl_minutes=1, max_fetches=10 ** 6 + 1)):
        with pytest.raises(ValueError):
            FetchPolicy(**bad)


def test_a_token_cannot_be_guessed_nor_read_in_a_log():
    one, two = new_token(), new_token()
    assert one != two and len(one) >= 43
    assert token_digest(one) == one[:8] + "…"
    assert token_digest("short") == "-" and token_digest("") == "-" and token_digest(None) == "-"
    assert token_digest("a b" * 20) == "-"
    assert token_digest("short", any_shape=True) == "short…"
    assert token_digest("short", any_shape=1) == "-"
    shown = repr(made(token=one))
    assert one not in shown and "list.pdf" not in shown and "bytes" not in shown


async def test_a_fetch_is_counted_only_when_it_is_served():
    store = InMemoryOutboundMediaStore(POLICY)
    await store.put(made(0))
    assert [(await store.claim("tok", now=NOW)).reason for _ in range(4)] == ["", "", "exhausted",
                                                                              "exhausted"]
    assert (await store.get("tok")).fetches == 2
    assert (await store.claim("tok", now=NOW + timedelta(hours=1))).reason == "expired"
    assert (await store.get("tok")).fetches == 2
    assert (await store.claim("other", now=NOW)).reason == "unknown"
    assert await store.get("other") is None


async def test_a_file_needs_a_token_and_a_tenant():
    store = InMemoryOutboundMediaStore(POLICY)
    for bad in (made(token=""), made(token="  "), made(tenant_id=""), made(tenant_id=None)):
        with pytest.raises(ValueError):
            await store.put(bad)


async def test_the_same_token_twice_never_starts_the_count_again():
    store = InMemoryOutboundMediaStore(POLICY)
    assert await store.put(made()) == "tok"
    await store.claim("tok", now=NOW)
    with pytest.raises(ValueError):
        await store.put(made())
    assert (await store.get("tok")).fetches == 1


async def _full():
    store = InMemoryOutboundMediaStore(POLICY)
    for name, hours in (("old", 5), ("edge", 4), ("new", 1), ("kept", 9)):
        await store.put(made(hours * 60, token=name))
    await store.put(made(token="odd", created_at=datetime(2001, 1, 1)))
    return store


async def left(store):
    return [n for n in ("old", "edge", "new", "kept", "odd") if await store.get(n) is not None]


async def test_only_the_literal_false_erases_and_it_erases_what_was_counted():
    store = await _full()
    assert await store.prune_older_than(4, pinned={"kept"}, now=NOW) == 1
    assert await store.prune_older_than(4, pinned={"kept"}, dry_run=0, now=NOW) == 1
    assert await store.prune_older_than(4, pinned={"kept"}, dry_run=None, now=NOW) == 1
    assert len(await left(store)) == 5
    assert await store.prune_older_than(4, pinned={"kept"}, dry_run=False, now=NOW) == 1
    assert await left(store) == ["edge", "new", "kept", "odd"]


async def test_not_knowing_what_is_pinned_erases_nothing():
    store = await _full()
    assert await store.prune_older_than(1, pinned=None, dry_run=False, now=NOW) == 0
    assert len(await left(store)) == 5
    assert await store.prune_older_than(4, pinned=(), dry_run=False) == 0      # the clock of the process
    assert await store.prune_older_than(4, pinned=(), dry_run=False, now=NOW) == 2


async def test_a_retention_is_a_number_above_zero():
    store = await _full()
    assert await store.prune_older_than(10 ** 6, pinned=(), now=NOW) == 0
    for hours in (0, 10 ** 6 + 1, -1, float("nan"), float("inf"), True, "24", None):
        with pytest.raises(ValueError):
            await store.prune_older_than(hours, pinned=(), dry_run=False, now=NOW)
    assert len(await left(store)) == 5
