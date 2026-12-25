"""A poll that was sent and the votes on it: `cogno_gateway.polls`.

The in-memory double is the contract a database adapter must honour too; the three distinctions of the
count each have their twin. Every name and id is invented."""

from __future__ import annotations

from cogno_gateway.polls import (InMemoryPollStore, PollRecord, PollResults, PollStore,
                                 PollVoteRecord, tally)

T, P = "tenant-a", "poll-1"


def _poll(*, tenant=T, poll_id=P, channel="telegram", recipient="", provider_message_id="m-1",
          provider_poll_id="tg-1") -> PollRecord:
    return PollRecord(
        tenant_id=tenant, poll_id=poll_id, channel=channel, conversation_id="room-1",
        recipient=recipient, persona_id="persona-1", question="Which slot?",
        options=("morning", "afternoon", "evening"), multiple=False,
        provider_message_id=provider_message_id, provider_poll_id=provider_poll_id)


async def _voted(*votes) -> PollResults:
    store = InMemoryPollStore()
    await store.create(_poll())
    for member, selected, retracted in votes:
        await store.record_vote(T, P, member, selected=selected, retracted=retracted)
    return await store.results(T, P)


def test_the_double_satisfies_the_protocol():
    assert isinstance(InMemoryPollStore(), PollStore)


async def test_a_poll_is_found_by_either_provider_id():
    store = InMemoryPollStore()
    await store.create(_poll())
    by_message = await store.by_provider_message(T, "telegram", "m-1")
    assert by_message is not None and by_message.poll_id == P
    by_poll = await store.by_provider_poll(T, "telegram", "tg-1")
    assert by_poll is not None and by_poll.options == ("morning", "afternoon", "evening")
    # another channel, another tenant and another id do not reach across
    assert await store.by_provider_message(T, "whatsapp", "m-1") is None
    assert await store.by_provider_message("tenant-b", "telegram", "m-1") is None
    assert await store.by_provider_message(T, "telegram", "m-2") is None
    assert await store.by_provider_poll(T, "whatsapp", "tg-1") is None
    assert await store.by_provider_poll("tenant-b", "telegram", "tg-1") is None
    assert await store.by_provider_poll(T, "telegram", "tg-2") is None


async def test_a_blank_provider_poll_id_never_matches_a_poll_kept_with_a_blank_one():
    store = InMemoryPollStore()
    await store.create(_poll(channel="whatsapp", provider_poll_id=""))
    assert await store.by_provider_poll(T, "whatsapp", "") is None
    assert await store.by_provider_message(T, "whatsapp", "m-1") is not None      # the control


async def test_a_poll_with_no_tenant_or_no_id_is_not_kept():
    store = InMemoryPollStore()
    await store.create(_poll(tenant=""))
    await store.create(_poll(poll_id=""))
    assert await store.by_provider_message("", "telegram", "m-1") is None
    assert await store.by_provider_message(T, "telegram", "m-1") is None


async def test_the_most_recent_vote_replaces_the_earlier_one():
    res = await _voted(("u-1", ["morning"], False), ("u-1", ["evening"], False))
    assert res.counts == {"morning": 0, "afternoon": 0, "evening": 1}
    assert res.voters == ("u-1",)


async def test_a_not_read_vote_is_never_zero_nor_an_option():
    res = await _voted(("u-1", ["morning"], False), ("u-2", None, False))
    assert res.counts == {"morning": 1, "afternoon": 0, "evening": 0}
    assert res.unread == 1 and res.voters == ("u-1",)


async def test_a_retracted_vote_leaves_the_count_and_is_reported_apart():
    res = await _voted(("u-1", ["afternoon"], False), ("u-1", ["afternoon"], True))
    assert res.counts == {"morning": 0, "afternoon": 0, "evening": 0}
    assert (res.retracted, res.unread, res.voters) == (1, 0, ())


async def test_a_retracted_vote_that_was_not_read_is_retracted_and_not_unread():
    res = await _voted(("u-1", None, True))
    assert (res.retracted, res.unread) == (1, 0)


async def test_votes_do_not_cross_tenants_or_polls_and_an_anonymous_one_is_not_kept():
    store = InMemoryPollStore()
    for tenant, poll_id in ((T, P), ("tenant-b", P), (T, "poll-2")):
        await store.create(_poll(tenant=tenant, poll_id=poll_id))
    await store.record_vote(T, P, "u-1", selected=["morning"], retracted=False)
    await store.record_vote(T, P, "", selected=["morning"], retracted=False)
    await store.record_vote("", P, "u-1", selected=["morning"], retracted=False)
    await store.record_vote(T, "", "u-1", selected=["morning"], retracted=False)
    assert (await store.results(T, P)).counts["morning"] == 1
    assert (await store.results("tenant-b", P)).counts["morning"] == 0
    assert (await store.results(T, "poll-2")).counts["morning"] == 0
    assert (await store.results("", P)).voters == () == (await store.results(T, "")).voters


async def test_results_of_an_unknown_poll_are_empty():
    assert await InMemoryPollStore().results(T, "poll-9") == PollResults()


def test_tally_counts_every_choice_of_a_multiple_answer_and_an_option_it_was_not_told_of():
    res = tally(("a", "b"), [("u-1", ("a", "b"), False), ("u-2", ("c",), False), ("u-3", (), False)])
    assert res.counts == {"a": 1, "b": 1, "c": 1}
    assert res.voters == ("u-1", "u-2", "u-3") and res.unread == 0


def test_a_vote_record_tells_not_read_from_an_empty_choice():
    not_read = PollVoteRecord(tenant_id=T, poll_id=P, identity_id="u", selected=None,
                              retracted=False)
    empty = PollVoteRecord(tenant_id=T, poll_id=P, identity_id="u", selected=(), retracted=False)
    assert not_read.selected is None and empty.selected == () and not_read != empty
