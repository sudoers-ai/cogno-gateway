"""The image dropped in a room just before the bot is called: `cogno_gateway.media_carry`.

The time is moved, never waited for. Every id is invented."""

from __future__ import annotations

import pytest

from cogno_gateway import InboundMessage, MediaRef, MessageKind
from cogno_gateway.media_carry import CARRY_KINDS, TTL_S, CarriedMedia, GroupMediaCarry, carriable

ROOM, OTHER_ROOM = "room-1", "room-2"
KEY = ("tenant-a", "whatsapp", ROOM, "author-1")


class _Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def clock():
    return _Clock()


@pytest.fixture
def cache(clock):
    return GroupMediaCarry(clock=clock)


def _keep(cache, key=KEY, ref="x", kind=MessageKind.IMAGE):
    cache.remember(*key, media=MediaRef(ref=ref), kind=kind)


@pytest.mark.parametrize("kind", sorted(MessageKind, key=lambda k: k.value))
def test_only_an_image_or_a_document_with_a_media_ref_is_worth_keeping(kind):
    def message(media):
        return InboundMessage(channel="whatsapp", sender=ROOM, kind=kind, media=media)
    assert carriable(message(MediaRef(ref="a"))) is (kind in (MessageKind.IMAGE,
                                                              MessageKind.DOCUMENT))
    assert carriable(message(None)) is False
    assert (kind in CARRY_KINDS) is (kind in (MessageKind.IMAGE, MessageKind.DOCUMENT))


def test_a_thing_that_is_no_message_is_not_carriable():
    assert carriable(None) is False and carriable(object()) is False


def test_the_author_takes_it_back_once(cache):
    _keep(cache)
    got = cache.take(*KEY)
    assert isinstance(got, CarriedMedia)
    assert (got.media.ref, got.kind, got.ts) == ("x", MessageKind.IMAGE, 1000.0)
    assert cache.take(*KEY) is None


@pytest.mark.parametrize("other", [
    ("tenant-b", "whatsapp", ROOM, "author-1"),
    ("tenant-a", "telegram", ROOM, "author-1"),
    ("tenant-a", "whatsapp", OTHER_ROOM, "author-1"),
    ("tenant-a", "whatsapp", ROOM, "author-2"),
])
def test_nobody_else_ever_reads_it(cache, other):
    _keep(cache)
    assert cache.take(*other) is None
    assert cache.take(*KEY) is not None                    # and asking did not consume it


def test_only_the_last_one_is_kept(cache):
    _keep(cache, ref="first")
    _keep(cache, ref="second", kind=MessageKind.DOCUMENT)
    got = cache.take(*KEY)
    assert (got.media.ref, got.kind) == ("second", MessageKind.DOCUMENT)
    assert cache.take(*KEY) is None


def test_the_window_includes_its_edge_and_nothing_past_it(cache, clock):
    _keep(cache)
    clock.t += TTL_S
    assert cache.take(*KEY) is not None
    _keep(cache)
    clock.t += TTL_S + 0.001
    assert cache.take(*KEY) is None
    clock.t = 1000.0
    assert cache.take(*KEY) is None                        # the stale one was dropped, not kept


def test_a_new_drop_prunes_what_expired(cache, clock):
    for n in range(5):
        _keep(cache, key=("tenant-a", "whatsapp", ROOM, f"author-{n}"))
    clock.t += TTL_S + 1
    _keep(cache)
    assert len(cache._by_key) == 1


def test_the_window_is_a_parameter(clock):
    cache = GroupMediaCarry(ttl_s=5.0, clock=clock)
    _keep(cache)
    clock.t += 6
    assert cache.take(*KEY) is None


def test_a_missing_part_of_the_key_is_the_same_as_a_blank_one(cache):
    cache.remember("tenant-a", "whatsapp", ROOM, None, media=MediaRef(ref="x"),
                   kind=MessageKind.IMAGE)
    assert cache.take("tenant-a", "whatsapp", ROOM, "author-1") is None
    assert cache.take("tenant-a", "whatsapp", ROOM, "") is not None
