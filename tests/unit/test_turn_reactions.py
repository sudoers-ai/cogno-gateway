"""One standing vote per (turn, member): `cogno_gateway.turn_reactions`.

The in-memory double is the contract a database adapter must honour too. Every id is invented."""

from __future__ import annotations

from cogno_gateway.turn_reactions import (InMemoryTurnReactionStore, TurnReaction,
                                          TurnReactionStore)

TURN = ("tenant-a", "session-1", 3)


def test_the_double_satisfies_the_protocol():
    assert isinstance(InMemoryTurnReactionStore(), TurnReactionStore)


def test_a_vote_is_a_value():
    vote = TurnReaction(identity_id="member-1", reaction="LIKE")
    assert vote == TurnReaction("member-1", "LIKE")
    assert vote != TurnReaction("member-2", "LIKE")


async def test_every_member_holds_one_vote_and_swapping_replaces_it():
    store = InMemoryTurnReactionStore()
    await store.record(*TURN, identity_id="member-1", reaction="LIKE")
    await store.record(*TURN, identity_id="member-2", reaction="LIKE")
    assert await store.votes(*TURN) == ["LIKE", "LIKE"]
    await store.record(*TURN, identity_id="member-1", reaction="DISLIKE")    # a swap, not a third
    assert sorted(await store.votes(*TURN)) == ["DISLIKE", "LIKE"]


async def test_a_vote_belongs_to_its_tenant_its_session_and_its_turn():
    store = InMemoryTurnReactionStore()
    await store.record(*TURN, identity_id="member-1", reaction="LIKE")
    assert await store.votes("tenant-b", "session-1", 3) == []
    assert await store.votes("tenant-a", "session-2", 3) == []
    assert await store.votes("tenant-a", "session-1", 4) == []
    assert await store.votes("tenant-a", "session-1", "3") == ["LIKE"]       # a turn is a number


async def test_an_anonymous_reactor_or_a_blank_key_records_nothing():
    store = InMemoryTurnReactionStore()
    await store.record(*TURN, identity_id="", reaction="LIKE")
    await store.record("", "session-1", 3, identity_id="member-1", reaction="LIKE")
    await store.record("tenant-a", "", 3, identity_id="member-1", reaction="LIKE")
    assert await store.votes(*TURN) == []
    assert await store.votes("", "session-1", 3) == [] == await store.votes("tenant-a", "", 3)


async def test_the_answer_is_a_copy():
    store = InMemoryTurnReactionStore()
    await store.record(*TURN, identity_id="member-1", reaction="LIKE")
    (await store.votes(*TURN)).append("DISLIKE")
    assert await store.votes(*TURN) == ["LIKE"]
