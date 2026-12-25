"""An id given as a whole number is the id its text spells, through every public function of the package. A
provider gives numbers where a host keeps text, and what was kept under ``7`` has to leave with ``"7"``."""

from __future__ import annotations

import inspect
import itertools
from enum import IntEnum
from types import SimpleNamespace

import pytest

from cogno_gateway.rooms.buffer import InMemoryRoomBuffer, RedisRoomBuffer, RoomBuffer, RoomLine
from cogno_gateway.rooms.helpers import (
    best_effort_append,
    best_effort_bot_sent_within,
    best_effort_recent,
    best_effort_replied_to_bot,
    record_bot_send,
)
from cogno_gateway.rooms.history import (
    AUTHOR_MEMBER,
    GroupHistoryStore,
    HistoryLine,
    HistoryReadLimits,
    InMemoryGroupHistoryStore,
    KeepingRoomBuffer,
    erase_room_history,
    keep_bot_line,
    keep_dropped_author,
    line_from_room,
    room_history,
    room_history_status,
    set_room_history,
)
from cogno_gateway.rooms.keys import KeyFamily, RoomKeyError, channel_name, id_text
from cogno_gateway.rooms.lock import count_room_busy
from cogno_gateway.rooms.mentions import Candidate, allowed, named_in_notice, place_named
from cogno_gateway.rooms.offtopic import (
    PauseTexts,
    company_toggle,
    dm_mute_state,
    mute_state,
    note_and_pause_text,
    note_dm_and_pause_text,
    tenant_in_list,
)
from cogno_gateway.types import Mention, SendResult

from tests.unit.rooms_fakes import LIMITS, Clock, FakeRedis, Names, room_keys

#: tenant, channel, room, person, message and one message more: as a host's text, and as the numbers a provider gives
#: (with the channel written another way, which is no other channel).
TEXT = SimpleNamespace(t="5", c="telegram", r="-42", p="7", m="9", more="20")
NUMBER = SimpleNamespace(t=5, c="Telegram", r=-42, p=7, m=9, more=20)
CHANGED = [(NUMBER, TEXT), (TEXT, NUMBER), (NUMBER, NUMBER)]
WAYS = ["written as a number", "asked as a number", "both"]


class Kind(IntEnum):
    SEVEN = 7


def test_what_the_text_of_an_id_is():
    assert [id_text(i) for i in ("7", 7, -42, 0, Kind.SEVEN, None, "", " a ")] == [
        "7", "7", "-42", "0", "7", "", "", " a "]
    for no_id in (True, False, b"7", 7.0, ["7"], int("9" * 4000, 16)):
        with pytest.raises(RoomKeyError) as refusal:
            id_text(no_id)
        assert "7" not in str(refusal.value) and "9999" not in str(refusal.value)
    assert channel_name("Telegram") == "telegram" and channel_name(5) == "5" and channel_name(None) == ""


# ── the buffer ────────────────────────────────────────────────────────────────────────────────────

def _said(i, message=None) -> RoomLine:
    return RoomLine(i.m if message is None else message, i.p, "Somebody", "hello", 1.0)


def _answer(i, first="bot:1") -> RoomLine:
    return RoomLine(first, "", "helper", "hi", 1.0, from_bot=True, answered=i.p, bot_ids=(first, i.more),
                    in_reply_to=i.m)


BUFFER = {
    "append": lambda b, i: b.append(i.t, i.c, i.r, _said(i)),
    "claim": lambda b, i: b.claim(i.t, i.c, i.r, i.m),
    "recent": lambda b, i: b.recent(i.t, i.c, i.r),
    "is_bot_message": lambda b, i: b.is_bot_message(i.t, i.c, i.r, 1 if i is NUMBER else "1"),
    "bot_sent_within": lambda b, i: b.bot_sent_within(i.t, i.c, i.r, 60),
    "purge_author": lambda b, i: b.purge_author(i.t, i.p),
    "purge_room": lambda b, i: b.purge_room(i.t, i.r),
    "purge_tenant": lambda b, i: b.purge_tenant(i.t),
    "note_offtopic": lambda b, i: b.note_offtopic(i.t, i.c, i.r, i.p),
    "is_muted": lambda b, i: b.is_muted(i.t, i.c, i.r, i.p),
    "note_dm_offtopic": lambda b, i: b.note_dm_offtopic(i.t, i.c, i.p),
    "is_dm_muted": lambda b, i: b.is_dm_muted(i.t, i.c, i.p),
    "put_slot": lambda b, i: b.put_slot("riddle", i.t, i.c, i.r, i.p, "new", ttl_s=9),
    "take_slot": lambda b, i: b.take_slot("riddle", i.t, i.c, i.r, i.p)}


async def _written(kind, i):
    clock = Clock()
    given = dict(keys=room_keys(), limits=LIMITS, clock=clock)
    buf = InMemoryRoomBuffer(**given) if kind == "memory" else RedisRoomBuffer(FakeRedis(clock), **given)
    await buf.append(i.t, i.c, i.r, _said(i))
    await buf.append(i.t, i.c, i.r, _answer(i, "bot:1"))
    await buf.put_slot("riddle", i.t, i.c, i.r, i.p, "old", ttl_s=9)
    for _ in range(LIMITS.offtopic_hits):
        await buf.note_offtopic(i.t, i.c, i.r, i.p)
        await buf.note_dm_offtopic(i.t, i.c, i.p)
    return buf


async def _left(buf) -> tuple:
    """What the room holds now, read as a host reads it: with text."""
    i, lines = TEXT, await buf.recent(TEXT.t, TEXT.c, TEXT.r)
    return ([(ln.message_id, ln.author_id, ln.answered, ln.bot_ids, ln.in_reply_to) for ln in lines],
            await buf.is_bot_message(i.t, i.c, i.r, "1"), await buf.is_muted(i.t, i.c, i.r, i.p),
            await buf.is_dm_muted(i.t, i.c, i.p), await buf.claim(i.t, i.c, i.r, i.m),
            await buf.take_slot("riddle", i.t, i.c, i.r, i.p))


async def _through(kind, door, written, asked) -> tuple:
    buf = await _written(kind, written)
    return await BUFFER[door](buf, asked), await _left(buf)


def test_the_table_has_every_door_of_the_contracts():
    assert set(BUFFER) == {n for n, _f in inspect.getmembers(RoomBuffer, inspect.isfunction) if n[0] != "_"}
    assert set(STORE) == {n for n, _f in inspect.getmembers(GroupHistoryStore, inspect.isfunction) if n[0] != "_"}


@pytest.mark.parametrize("written, asked", CHANGED, ids=WAYS)
@pytest.mark.parametrize("door", list(BUFFER))
@pytest.mark.parametrize("kind", ["memory", "redis"])
async def test_every_door_of_the_buffer(kind, door, written, asked):
    assert await _through(kind, door, written, asked) == await _through(kind, door, TEXT, TEXT)


async def test_a_purge_by_text_takes_what_a_number_wrote():
    """The case itself, and not only that both ways agree."""
    for kind, (written, asked) in itertools.product(("memory", "redis"), CHANGED):
        buf = await _written(kind, written)
        assert await buf.purge_author(asked.t, asked.p) == 2 and await buf.recent(TEXT.t, TEXT.c, TEXT.r) == []


async def test_a_line_with_no_list_of_ids_is_kept_with_none():
    for kind in ("memory", "redis"):
        buf = await _written(kind, TEXT)
        assert await buf.append(TEXT.t, TEXT.c, TEXT.r, RoomLine("m", "8", "L", "x", 1.0, bot_ids=None))
        assert (await buf.recent(TEXT.t, TEXT.c, TEXT.r))[-1].bot_ids == ()


async def test_a_line_whose_id_nobody_could_look_for_is_not_kept():
    for kind, bad in itertools.product(("memory", "redis"), (b"7", True, 7.5)):
        buf = await _written(kind, TEXT)
        for line in (RoomLine("m", bad, "L", "x", 1.0), RoomLine(bad, "7", "L", "x", 1.0),
                     RoomLine("bot:5", "", "h", "x", 1.0, True, bad), RoomLine("bot:5", "", "h", "x", 1.0, True, "", (bad,))):
            with pytest.raises(RoomKeyError):
                await buf.append(TEXT.t, TEXT.c, TEXT.r, line)
        assert len(await buf.recent(TEXT.t, TEXT.c, TEXT.r)) == 2


def test_the_keys_and_the_purges_of_a_number():
    keys = room_keys(families=(KeyFamily("dm_note", "person", canonical_person=True),))
    for i in (TEXT, NUMBER):
        assert keys.claim(i.t, i.c, i.r, i.m) == "room:5:telegram:-42:id:9"
        assert keys.family_key("dm_note", i.t, i.c, i.p) == "dm_note:5:telegram:7"
        assert any(scan.owns("dm_note:5:telegram:7") for scan in keys.person_scans(i.t, i.p))
        assert keys.is_lines_key(i.t, "room:5:telegram:-42")
    for no_id in (b"9", True):
        with pytest.raises(RoomKeyError):
            keys.claim(TEXT.t, TEXT.c, TEXT.r, no_id)
    assert keys.person_scans(5, 7) == keys.person_scans("5", "7")


# ── the long store ────────────────────────────────────────────────────────────────────────────────

def _row(i, message=None, kind=AUTHOR_MEMBER) -> HistoryLine:
    return HistoryLine(i.t, i.r, i.m if message is None else message, i.c, i.p, kind, "hello", 100.0)


SPAN = dict(since=0.0, before=1e9, limit=9)
STORE = {
    "keep": lambda s, i: s.keep(_row(i)),
    "stats": lambda s, i: s.stats(i.t, i.c, i.r),
    "read_room": lambda s, i: s.read_room(i.t, i.c, i.r, **SPAN),
    "rooms_of_author": lambda s, i: s.rooms_of_author(i.t, i.p),
    "loaded_state": lambda s, i: s.loaded_state(i.t, i.c, i.r),
    "replace_loaded": lambda s, i: s.replace_loaded(i.t, i.c, i.r, [_row(i, "old:3")]),
    "purge_loaded": lambda s, i: s.purge_loaded(i.t, i.c, i.r),
    "last_line_at": lambda s, i: s.last_line_at(i.t, i.c, i.r),
    "unread_authors": lambda s, i: s.unread_authors(i.t, i.c, i.r, min_lines=1, read_before=1e9),
    "unread_by_author": lambda s, i: s.unread_by_author(i.t, i.c, i.r, i.p, limit=9),
    "mark_read": lambda s, i: s.mark_read(i.t, i.c, i.r, i.p, [i.m], at=5.0),
    "passes_since": lambda s, i: s.passes_since(i.t, since=1.0),
    "purge_room": lambda s, i: s.purge_room(i.t, i.c, i.r),
    "purge_room_id": lambda s, i: s.purge_room_id(i.t, i.r),
    "purge_author": lambda s, i: s.purge_author(i.t, i.p),
    "purge_tenant": lambda s, i: s.purge_tenant(i.t),
    "expire": lambda s, i: s.expire(now=1e9, retention_days=1, loaded_retention_days=1)}


async def _stored(i) -> InMemoryGroupHistoryStore:
    kept = InMemoryGroupHistoryStore(canonical_person=str.strip, loaded_prefix="old:")
    kept.set_room_switch(i.t, i.c, i.r, True)
    kept.set_learn_switch(i.t, i.c, i.r, True)
    kept.set_person(i.t, i.p, "Ana")
    await kept.keep(_row(i))
    await kept.keep(_row(i, 10))
    await kept.mark_read(i.t, i.c, i.r, i.p, [10], at=4.0)
    await kept.replace_loaded(i.t, i.c, i.r, [_row(i, "old:1")])
    return kept


async def _store_through(door, written, asked) -> tuple:
    kept = await _stored(written)
    return await STORE[door](kept, asked), kept._rows, kept._read_at


@pytest.mark.parametrize("written, asked", CHANGED, ids=WAYS)
@pytest.mark.parametrize("door", list(STORE))
async def test_every_door_of_the_long_store(door, written, asked):
    assert await _store_through(door, written, asked) == await _store_through(door, TEXT, TEXT)
    kept = await _stored(written)
    assert {v for row in kept._rows.values() for v in (row.tenant_id, row.group_id, row.author_user_id)} == {
        "5", "-42", "7"}


async def test_a_row_is_kept_as_it_is_looked_for():
    for i in (TEXT, NUMBER):
        kept = await _stored(TEXT)
        given = HistoryLine(i.t, i.r, "bot:5", i.c, "", "bot", "hello", 100.0, i.p, i.m)
        assert await kept.keep(given) is True
        stored = kept._rows[("5", "telegram", "-42", "bot:5")]
        assert (stored.channel, stored.answered_user_id, stored.in_reply_to) == ("telegram", "7", "9")


def _switches(kept, on, i) -> bool:
    kept.set_room_switch(i.t, i.c, i.r, on)
    kept.set_learn_switch(i.t, i.c, i.r, on)
    kept.set_person(i.t, i.p, "Ana", enabled=on)
    return bool(kept._on or kept._learn or kept._people)


async def test_what_is_set_by_a_number_is_unset_by_its_text():
    for written, asked in CHANGED:
        kept = await _stored(written)
        assert _switches(kept, True, asked) and len(kept._on) == len(kept._learn) == len(kept._people) == 1
        assert not _switches(kept, False, asked)


class Spy:
    """A host's own store, or its table of rooms: it only says what it was asked with."""

    def __init__(self) -> None:
        self.asked: list = []
        self.room = SimpleNamespace(channel="telegram", group_id=-42, keep_history=True)

    def __getattr__(self, name):
        async def door(*args, **kwargs):
            self.asked.append((name, *args))
            return {"list_groups": [self.room], "update_policy": self.room, "stats": (0, None),
                    "read_room": []}.get(name, 0)
        return door


async def _everything_that_reaches_a_host(i) -> list:
    spy, clock = Spy(), Clock()
    inner = InMemoryRoomBuffer(keys=room_keys(), limits=LIMITS, clock=clock)
    buf = KeepingRoomBuffer(inner, spy, enabled=lambda: True, redact=str, max_chars=99, clock=clock)
    where = dict(tenant_id=i.t, channel=i.c, group_id=i.r)
    await buf.append(i.t, i.c, i.r, _said(i))
    await buf.append(i.t, i.c, i.r, _answer(i))
    await keep_dropped_author(buf, message_id=11 if i is NUMBER else "11", author_user_id=i.p,
                              author_kind=AUTHOR_MEMBER, text="x", **where)
    await keep_bot_line(buf, message_id=12 if i is NUMBER else "12", text="x", answered_user_id=i.p, **where)
    await buf.purge_author(i.t, i.p)
    await buf.purge_room(i.t, i.r)
    await buf.purge_tenant(i.t)
    limits = HistoryReadLimits(days=1, lines=9, chars=9, bot_days=1, bot_lines=9)
    await room_history(buf, keep_history=True, before=5.0, limits=limits, row=str, **where)
    await room_history_status(spy, i.t, i.c, i.r, keep_history=True)
    await erase_room_history(spy, i.t, i.c, i.r, erasers={"notes": spy.erase})
    change = await set_room_history(spy, spy, i.t, i.c, i.r, False, available=True, erasers={},
                                    on_changed=lambda t: spy.asked.append(("changed", t)))
    assert change.ok
    return spy.asked


async def test_a_hosts_store_is_asked_with_text_whatever_was_given():
    asked = await _everything_that_reaches_a_host(NUMBER)
    assert asked == await _everything_that_reaches_a_host(TEXT) and len(asked) == 15
    for _name, *args in asked:
        for arg in args:
            ids = [arg] if not isinstance(arg, HistoryLine) else [
                arg.tenant_id, arg.group_id, arg.message_id, arg.author_user_id, arg.answered_user_id, arg.in_reply_to]
            assert all(isinstance(value, (str, dict)) for value in ids), (_name, args)


def test_a_rooms_line_as_a_stored_one():
    for i in (TEXT, NUMBER):
        row = line_from_room(i.t, i.c, i.r, _answer(i, i.m), redact=str, max_chars=9)
        assert (row.tenant_id, row.group_id, row.message_id, row.answered_user_id, row.in_reply_to) == (
            "5", "-42", "9", "7", "9")


# ── the doors of a turn, the pause, the marks and the busy room ───────────────────────────────────

async def test_the_doors_of_a_turn():
    async def turn(i, asked):
        buf = InMemoryRoomBuffer(keys=room_keys(), limits=LIMITS, clock=Clock())
        room, there = (i.t, i.c, i.r), (asked.t, asked.c, asked.r)
        assert await best_effort_append(buf, *room, _said(i))
        assert await record_bot_send(buf, *room, sent=SendResult(True, [i.m]), text="x", bot_label="h", answered=i.p,
                                     in_reply_to=i.m, clock=lambda: 1.0)
        return (await best_effort_recent(buf, *there, exclude=asked.m),
                await best_effort_replied_to_bot(buf, *there, stanza_id=asked.m),
                await best_effort_bot_sent_within(buf, *there, seconds=9), await buf.purge_author(asked.t, asked.p))

    expected = await turn(TEXT, TEXT)
    assert [line.message_id for line in expected[0]] == ["bot:9"] and expected[1:] == (True, True, 2)
    for written, asked in CHANGED:
        assert await turn(written, asked) == expected


async def test_an_exclusion_nobody_can_read_is_no_context():
    buf = await _written("memory", TEXT)
    assert await best_effort_recent(buf, TEXT.t, TEXT.c, TEXT.r, exclude=b"9") == []


async def test_the_pause():
    given = dict(enabled=True, exempt_roles=frozenset({"TEAM"}))
    say = dict(limit=LIMITS.offtopic_hits, texts=PauseTexts("Wait, {name}.", "Wait."), name_form=str, **given)
    for written, asked in CHANGED:
        buf = InMemoryRoomBuffer(keys=room_keys(), limits=LIMITS, clock=Clock())
        i, said, private = written, "", ""
        for _ in range(LIMITS.offtopic_hits):
            said += await note_and_pause_text(buf, i.t, i.c, i.r, i.p, "GUEST", **say)
            private += await note_dm_and_pause_text(buf, i.t, i.c, i.p, "GUEST", **say)
        assert (said, private) == ("Wait.", "Wait.")
        assert (await mute_state(buf, asked.t, asked.c, asked.r, asked.p, "GUEST", **given)).name == "MUTED"
        assert (await dm_mute_state(buf, asked.t, asked.c, asked.p, "GUEST", **given)).name == "MUTED"

    class Tenants:
        async def get(self, tenant_id):
            return SimpleNamespace(settings={"pause": True}) if tenant_id == "5" else None

    for i in (TEXT, NUMBER):
        assert await company_toggle(Tenants(), i.t, "pause") is True and tenant_in_list(i.t, "4,5")


def test_the_marks():
    names, channel = Names(), SimpleNamespace(mention_token=lambda user_id, label: f"@{user_id}")
    for (written, asked), team in itertools.product(CHANGED, (True, False)):
        people = [Candidate(written.p, "Ana", "OWNER"), Candidate("8", "Bia")]
        marks = allowed(people[0] if team else None, people, {asked.p, 8}, cap=5, team_roles=frozenset({"OWNER"}),
                        team_send=True)
        assert marks == [Mention("7", "Ana"), Mention("8", "Bia")]
        assert place_named(channel, "Ana, Bia", marks, names)[0] == "@7, @8"
        twice = [Candidate(written.p, "Ana"), Candidate(asked.p, "ANA")]
        assert named_in_notice("Ana, come", twice, names).members == (twice[0],)


async def test_a_busy_room_is_counted_under_text():
    for i in (TEXT, NUMBER):
        books: list = []
        await count_room_busy(tenant_id=i.t, session_id=i.r, identity_id=i.p, waited_ms=1.0, on_usage=books.append,
                              on_turn=None)
        assert [(b.tenant_id, b.session_id, b.identity_id) for b in books] == [("5", "-42", "7")]
