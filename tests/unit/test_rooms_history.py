"""The long store: what is kept, who reads it, for how long, and how it is erased."""

from __future__ import annotations

import itertools
import logging
import random
from types import SimpleNamespace

import pytest

from cogno_gateway.rooms.buffer import InMemoryRoomBuffer, RedisRoomBuffer, RoomBuffer, RoomLine
from cogno_gateway.rooms.helpers import record_bot_send
from cogno_gateway.rooms.history import (
    AUTHOR_BOT,
    AUTHOR_MEMBER,
    AUTHOR_UNREGISTERED,
    GROUP_NOT_FOUND,
    HISTORY_UNAVAILABLE,
    KEEP_HISTORY_INVALID,
    GroupHistoryStore,
    HistoryLine,
    HistoryReadLimits,
    InMemoryGroupHistoryStore,
    KeepingRoomBuffer,
    RoomHistoryChange,
    RoomPurgeError,
    bot_audio_line,
    bot_poll_line,
    erase_room_history,
    history_expiry_sweeper,
    is_loaded,
    keep_bot_line,
    keep_dropped_author,
    line_from_room,
    masked_text,
    repeats_a_bot_line,
    read_room_history,
    room_history,
    room_history_status,
    set_room_history,
)
from cogno_gateway.rooms.keys import RoomKeyError
from cogno_gateway.types import SendResult

from tests.unit.rooms_fakes import LIMITS, Clock, FakeRedis, bot, digits_only, member, room_keys

HERE = ("acme", "telegram", "r1")
ROOM = HERE
DAY = 86400.0
SECRET = "redis://user:hunter2@cache"
READ = HistoryReadLimits(days=7, lines=4, chars=40, bot_days=14, bot_lines=9)


def hide(text: str) -> str:
    return text.replace("12345678", "[NUM]")


def row(message_id="m1", author="ana", at=100.0, *, tenant="acme", channel="telegram", room="r1",
        kind=AUTHOR_MEMBER, text="hi", answered="") -> HistoryLine:
    return HistoryLine(tenant_id=tenant, group_id=room, message_id=message_id, channel=channel,
                       author_user_id=author, author_kind=kind, text=text, at=at, answered_user_id=answered)


def store(*rooms, people=("ana", "bia"), learn=True) -> InMemoryGroupHistoryStore:
    out = InMemoryGroupHistoryStore(canonical_person=digits_only, loaded_prefix="old:")
    for tenant, channel, room in rooms or (ROOM,):
        out.set_room_switch(tenant, channel, room, True)
        out.set_learn_switch(tenant, channel, room, learn)
        for person in people:
            out.set_person(tenant, person, person.title())
    return out


class World:
    def __init__(self, *rooms, on=True, **more) -> None:
        self.clock, self.on = Clock(), on
        self.store = store(*rooms)
        self.inner = InMemoryRoomBuffer(keys=room_keys(), limits=LIMITS, clock=self.clock)
        self.buf = KeepingRoomBuffer(self.inner, self.store, **{**dict(
            enabled=lambda: self.on, redact=hide, max_chars=20, clock=self.clock), **more})


def texts(kept: InMemoryGroupHistoryStore) -> list:
    return [r.text for r in kept._rows.values()]


class Broken:
    """A store or a buffer whose every door fails, with a text that must not be repeated."""

    def __getattr__(self, name):
        async def fail(*a, **k):
            raise ConnectionError(SECRET)
        return fail


# ── one line ──────────────────────────────────────────────────────────────────────────────────────

def test_a_text_is_masked_before_it_is_cut():
    assert masked_text("call 12345678 now", redact=hide, max_chars=8) == "call [NU"
    assert masked_text("call 12345678", redact=hide, max_chars=99) == "call [NUM]"
    assert masked_text(None, redact=hide, max_chars=5) == ""
    # A mask longer than what it hid does not cut a text that fitted.
    assert masked_text("ab", redact=lambda t: "[HIDDEN]", max_chars=2) == "[HIDDEN]"


def test_a_mask_that_gives_no_text_is_refused_and_the_text_is_not_repeated():
    with pytest.raises(TypeError) as refusal:
        masked_text("12345678", redact=lambda t: None, max_chars=5)
    assert "1234" not in str(refusal.value)
    with pytest.raises(TypeError):
        masked_text("1234", redact=lambda t: None, max_chars=5)
    for bad in (0, -1, None, True):
        with pytest.raises(ValueError):
            masked_text("x", redact=hide, max_chars=bad)


def test_no_more_of_a_text_is_read_than_any_message_has():
    seen = []
    masked_text("x" * 1_000_000, redact=lambda t: seen.append(len(t)) or t, max_chars=5)
    assert seen == [65_536]


def test_the_lines_for_an_audio_and_a_poll():
    assert bot_audio_line(" hi ", " calm ") == "[audio · calm] hi"
    assert bot_audio_line("hi", marker="voix") == "[voix] hi" and bot_audio_line(None) == "[audio]"
    assert bot_poll_line("Which?", ["a", " ", " b "]) == "[poll] Which? — a / b"
    assert bot_poll_line("Which?", (), marker="sondage") == "[sondage] Which?" and bot_poll_line("", None) == "[poll]"


def test_a_room_line_as_a_stored_one():
    given = dict(redact=hide, max_chars=20, clock=lambda: 7.0)
    said = line_from_room(*HERE[:2], "r1", member("m", "ana", "x 12345678", ts=0.0, answered="bia",
                                                 in_reply_to="q"), **given)
    assert said == HistoryLine("acme", "r1", "m", "telegram", "ana", AUTHOR_MEMBER, "x [NUM]", 7.0)
    answer = line_from_room("acme", "telegram", "r1", RoomLine("bot:9", "who", "h", "x", 5.0, True, "ana", (), "m"),
                            **given)
    assert answer == HistoryLine("acme", "r1", "bot:9", "telegram", "", AUTHOR_BOT, "x", 5.0, "ana", "m")
    forged = line_from_room("acme", "telegram", "r1", RoomLine("m", "ana", "h", "x", 5.0, 1), **given)
    assert forged.author_kind == AUTHOR_MEMBER and forged.author_user_id == "ana"
    assert "NUM" not in repr(said) and "ana" not in repr(said)
    for from_bot in (True, False):
        bare = line_from_room("acme", None, "r1", RoomLine("m", None, "h", None, None, from_bot, None, (), None), **given)
        assert (bare.channel, bare.author_user_id, bare.answered_user_id, bare.in_reply_to, bare.text) == ("",) * 5
        assert bare.at == 7.0


def test_a_loaded_line_is_known_by_a_prefix_that_says_something():
    assert is_loaded("old:1", prefix="old:") and not is_loaded("m1", prefix="old:")
    for make in (lambda: is_loaded("m", prefix=""),
                 lambda: InMemoryGroupHistoryStore(canonical_person=str, loaded_prefix="")):
        with pytest.raises(ValueError):
            make()


# ── the store ─────────────────────────────────────────────────────────────────────────────────────

def test_it_is_the_contract():
    assert isinstance(store(), GroupHistoryStore) and isinstance(World().buf, RoomBuffer)


async def test_a_line_is_kept_once_and_only_where_the_room_turned_it_on():
    kept = store()
    assert await kept.keep(row()) and not await kept.keep(row(text="again"))
    assert not await kept.keep(row(room="r2")) and not await kept.keep(row(tenant="globex"))
    assert not await kept.keep(row(channel="whatsapp"))
    kept.set_room_switch(*ROOM, False)
    assert not await kept.keep(row("m2")) and texts(kept) == ["hi"]
    kept.set_room_switch(*ROOM, 1)
    assert not await kept.keep(row("m2"))


async def test_what_the_store_refuses():
    kept = store()
    for bad in (row(tenant=""), row(room=" "), row(tenant=None), row(room=None), row(channel=""), row(channel=None)):
        with pytest.raises(RoomKeyError):
            await kept.keep(bad)
    for at in (float("nan"), float("inf"), None):
        with pytest.raises(ValueError, match="time"):
            await kept.keep(row(at=at))
    for call in (lambda: kept.set_person("", "ana", "Ana"), lambda: kept.set_room_switch("acme", "telegram", "", True),
                 lambda: kept.set_room_switch("acme", "", "r1", True),
                 lambda: kept.set_learn_switch("", "telegram", "r1", True)):
        with pytest.raises(RoomKeyError):
            call()
    for purge in (kept.purge_room("", "telegram", "r1"), kept.purge_room("acme", "telegram", ""),
                  kept.purge_room("acme", "", "r1"), kept.purge_room("acme", None, "r1"),
                  kept.purge_room(None, "telegram", "r1"), kept.purge_room("acme", "telegram", None),
                  kept.purge_room_id("", "r1"), kept.purge_room_id("acme", " "), kept.purge_room_id("acme", None),
                  kept.purge_author("acme", " "), kept.purge_author("", "ana"), kept.purge_author("acme", None),
                  kept.purge_tenant(""), kept.purge_tenant(None)):
        with pytest.raises(RoomKeyError):
            await purge


async def _read(kept, *room, since=0.0, before=1e9, limit=99, **more):
    return [line.message_id for line in await kept.read_room(*(room or ROOM), since=since, before=before,
                                                             limit=limit, **more)]


async def test_who_reads_what_of_a_room():
    kept = store()
    kept.set_person("acme", "cid", "Cid", enabled=False)
    for line in (row("m3", at=3), row("m1", at=1), row("m2", "bia", at=2), row("m4", "cid", at=4),
                 row("m5", "eva", at=5, kind=AUTHOR_UNREGISTERED), row("m6", "ana", at=6, kind=AUTHOR_UNREGISTERED),
                 row("bot:1", "", at=7, kind=AUTHOR_BOT)):
        assert await kept.keep(line)
    assert await _read(kept) == ["m1", "m2", "m3", "bot:1"]
    assert await _read(kept, limit=1) == ["bot:1"]
    assert await _read(kept, limit=2) == ["m3", "bot:1"] and await _read(kept, since=2, before=7) == ["m2", "m3"]
    assert await _read(kept, bot_only=True) == ["bot:1"]
    assert await _read(kept, limit=0) == [] == await _read(kept, limit=-1)
    (first, *_rest, last) = await kept.read_room(*ROOM, since=0, before=9, limit=9)
    assert (first.author_label, first.from_bot, last.author_label, last.from_bot) == ("Ana", False, "", True)
    assert await kept.stats(*ROOM) == (7, 1) and await kept.last_line_at(*ROOM) == 7
    for other in (("acme", "telegram", "r2"), ("acme", "whatsapp", "r1")):
        assert await kept.stats(*other) == (0, None) and await kept.last_line_at(*other) is None
    kept.set_person("acme", "bia", "", enabled=False)
    assert await _read(kept) == ["m1", "m3", "bot:1"]
    kept.set_room_switch(*ROOM, False)
    assert await _read(kept) == []


async def test_a_person_is_found_by_the_other_spelling_of_their_id():
    kept = store(ROOM, ("acme", "whatsapp", "r2"), ("globex", "telegram", "r7"))
    await kept.keep(row("m1", "79"))
    await kept.keep(row("m2", "+7 9", channel="whatsapp", room="r2"))
    assert await kept.keep(row("m3", "79", tenant="globex", room="r7"))
    await kept.keep(row("bot:1", "", kind=AUTHOR_BOT, answered="79"))
    await kept.keep(row("bot:2", "", kind=AUTHOR_BOT))
    assert await kept.rooms_of_author("acme", "+7 9") == [("telegram", "r1"), ("whatsapp", "r2")]
    assert await kept.rooms_of_author("acme", "79") == [("telegram", "r1")]
    assert await kept.rooms_of_author("acme", "") == []
    assert await kept.rooms_of_author("globex", "79") == [("telegram", "r7")]
    assert await kept.purge_author("acme", "+7 9") == 3
    assert sorted(k[3] for k in kept._rows) == ["bot:2", "m3"]


async def test_loaded_lines_take_the_place_of_the_ones_loaded_before():
    kept = store()
    await kept.keep(row("live", at=50))
    await kept.keep(row("old:9", at=60))                    # a live line whose sender's app chose this id
    assert await kept.replace_loaded(*ROOM, [row("old:1", at=1), row("old:2", at=2), row("old:9", at=3)]) == (0, 2)
    assert await kept.loaded_state(*ROOM) == (2, 50)
    assert await kept.replace_loaded(*ROOM, [row("old:3", at=3)]) == (2, 1)
    assert sorted(k[3] for k in kept._rows) == ["live", "old:3", "old:9"]
    for wrong in (row("old:4", room="r2"), row("old:4", tenant="globex"), row("old:4", channel="whatsapp"),
                  row("old:4", at=float("nan"))):
        with pytest.raises(ValueError):
            await kept.replace_loaded(*ROOM, [wrong])
    assert await kept.loaded_state(*ROOM) == (1, 50)         # refused before anything was removed
    assert await kept.purge_loaded(*ROOM) == 1 and await kept.loaded_state(*ROOM) == (0, 50)
    assert await kept.replace_loaded("acme", "telegram", "r2", []) is None
    assert await kept.replace_loaded("acme", "whatsapp", "r1", []) is None
    assert await kept.mark_read(*ROOM, "ana", ["live"], at=0.0) == 1
    assert await kept.purge_loaded(*ROOM) == 0                # a live line read at that time is not a loaded one


async def test_what_the_learning_step_reads():
    kept = store()
    for line in (row("m2", at=2), row("m1", at=1), row("m3", "bia", at=3), row("x", "eva", at=4),
                 row("bot:1", "", kind=AUTHOR_BOT), row("u1", kind=AUTHOR_UNREGISTERED)):
        await kept.keep(line)

    async def unread(who="ana", **more):
        return [line.message_id for line in await kept.unread_by_author(*ROOM, who, **{"limit": 9, **more})]

    async def authors(least=1, before=1e9):
        return await kept.unread_authors(*ROOM, min_lines=least, read_before=before)

    assert await unread() == ["m1", "m2"] and await unread(limit=1) == ["m1"] and await unread(limit=0) == []
    assert await unread("eva") == [] and await unread("") == [] and await unread(limit=-1) == []
    assert await authors() == ["ana", "bia"] and await authors(2) == ["ana"]
    assert await kept.mark_read(*ROOM, "ana", ["m1", "m3", "nope", "bot:1", "u1"], at=500.0) == 1
    assert await kept.mark_read(*ROOM, "ana", ["m1"], at=900.0) == 0
    assert await unread() == ["m2"] and await unread("bia") == ["m3"]
    assert await authors(before=500.0) == ["bia"] and await authors(before=501.0) == ["ana", "bia"]
    assert await kept.passes_since("acme", since=500.0) == 1
    assert await kept.passes_since("acme", since=501.0) == 0 == await kept.passes_since("globex", since=0)
    await kept.mark_read(*ROOM, "ana", ["m2"], at=600.0)
    assert await kept.passes_since("acme", since=0) == 1     # one person in one room, however many lines
    kept.set_learn_switch(*ROOM, False)
    assert await unread("bia") == [] == await authors()
    kept.set_learn_switch(*ROOM, True)
    kept.set_room_switch(*ROOM, False)
    assert await unread("bia") == [] == await authors()


async def test_a_mark_goes_with_its_line():
    kept = store()
    await kept.keep(row())
    await kept.mark_read(*ROOM, "ana", ["m1"], at=5.0)
    await kept.purge_author("acme", "ana")
    assert await kept.passes_since("acme", since=0) == 0
    await kept.keep(row())
    assert len(await kept.unread_by_author(*ROOM, "ana", limit=9)) == 1


async def test_each_line_lives_its_own_retention():
    kept, now = store(), 1000 * DAY
    for line in (row("m1", at=now - 10 * DAY), row("m2", at=now - 10 * DAY - 1), row("old:x", at=now - 11 * DAY)):
        await kept.keep(line)
    await kept.replace_loaded(*ROOM, [row("old:1", at=now - 20 * DAY), row("old:2", at=now - 20 * DAY - 1)])
    assert await kept.expire(now=now, retention_days=10, loaded_retention_days=20) == 3
    assert sorted(k[3] for k in kept._rows) == ["m1", "old:1"]


@pytest.mark.parametrize("bad", [0, -1, None, True, "90", float("nan"), float("inf")], ids=lambda v: repr(v))
async def test_a_retention_that_says_nothing_erases_nothing(bad):
    kept = store()
    await kept.keep(row())
    for given in (dict(retention_days=bad, loaded_retention_days=5), dict(retention_days=5, loaded_retention_days=bad)):
        with pytest.raises(ValueError):
            await kept.expire(now=1e9, **given)
        with pytest.raises(ValueError):
            history_expiry_sweeper(kept, **given)
    with pytest.raises(ValueError, match="now"):
        await kept.expire(now=bad, retention_days=5, loaded_retention_days=5)
    assert len(kept._rows) == 1


async def test_the_sweep_says_how_many_went(caplog):
    caplog.set_level(logging.INFO)
    kept = store()
    await kept.keep(row(at=1.0))
    sweep = history_expiry_sweeper(kept, retention_days=1, loaded_retention_days=1)
    assert await sweep(5 * DAY) == 1 and await sweep(5 * DAY) == 0
    assert caplog.text.count("event=group_history_expired count=1") == 1 and "acme" not in caplog.text


# ── the cross matrix, for the long store ──────────────────────────────────────────────────────────

TENANTS = ["acme", "acme:r1", "*"]
CHANNELS = ["telegram", "whatsapp"]
ROOMS = ["r1", "acme", "telegram"]
#: Every id is given on every channel, and one is a channel's name.
CELLS = list(itertools.product(TENANTS, CHANNELS, ROOMS))


async def _full() -> InMemoryGroupHistoryStore:
    kept = store(*CELLS)
    for (t, c, r), who in itertools.product(CELLS, ("ana", "bia")):
        here = dict(tenant=t, channel=c, room=r, at=100)
        await kept.keep(row(f"m-{who}", who, text=f"{t}|{c}|{r}|{who}", **here))
        await kept.keep(row(f"bot:{who}", "", kind=AUTHOR_BOT, answered=who, **here))
    for t, c, r in CELLS:
        await kept.replace_loaded(t, c, r, [row("old:1", "bia", tenant=t, channel=c, room=r, at=100)])
    return kept


async def _cell(kept, t, c, r) -> tuple:
    here = (t, c, r)
    return (await kept.stats(*here), await _read(kept, *here), await kept.loaded_state(*here),
            await kept.last_line_at(*here), await kept.unread_authors(*here, min_lines=1, read_before=1e9),
            [line.text for line in await kept.unread_by_author(*here, "ana", limit=9)],
            (c, r) in await kept.rooms_of_author(t, "ana"))


@pytest.mark.parametrize("cell", CELLS, ids=lambda c: "/".join(c))
async def test_no_operation_on_one_room_reaches_another(cell):
    t, c, r = cell
    untouched = await _full()
    before = {other: await _cell(untouched, *other) for other in CELLS}
    for name, act, gone in (
            ("purge_room", lambda s: s.purge_room(*cell), lambda k: k[:3] == cell),
            ("purge_room_id", lambda s: s.purge_room_id(t, r), lambda k: (k[0], k[2]) == (t, r)),
            ("purge_loaded", lambda s: s.purge_loaded(*cell), lambda k: k[:3] == cell and k[3] == "old:1"),
            ("replace_loaded", lambda s: s.replace_loaded(*cell, []), lambda k: k[:3] == cell and k[3] == "old:1"),
            ("purge_author", lambda s: s.purge_author(t, "ana"), lambda k: k[0] == t and "ana" in k[3]),
            ("purge_tenant", lambda s: s.purge_tenant(t), lambda k: k[0] == t),
            ("mark_read", lambda s: s.mark_read(*cell, "ana", ["m-ana"], at=5.0), lambda k: False),
            ("off", lambda s: _now(s.set_room_switch(*cell, False)), lambda k: False)):
        kept = await _full()
        rows = dict(kept._rows)
        await act(kept)
        assert {k for k in rows if k not in kept._rows} == {k for k in rows if gone(k)}, name
        for other in CELLS:
            if other != cell and not any(gone((*other, i)) for i in ("m-ana", "bot:ana", "old:1")):
                assert await _cell(kept, *other) == before[other], (name, other)
        assert await kept.passes_since(t, since=1) == int(name == "mark_read")


async def _now(done) -> None:
    """A step that is not a coroutine, as one."""


async def test_reading_one_room_gives_only_its_own_lines():
    """Tenant × channel × room, the same ids on every channel, written in a random order through every door a
    line has: whatever a reading door gives was written into that room."""
    dice = random.Random(20)
    w = World(*CELLS, max_chars=80)
    written: "dict[tuple, list]" = {cell: [] for cell in CELLS}
    for n in range(len(CELLS) * 12):
        t, c, r = cell = dice.choice(CELLS)
        who, text, i = dice.choice(("ana", "bia")), "|".join((*cell, str(n))), str(dice.randint(1, 9999))
        where = dict(tenant_id=t, channel=dice.choice((c, c.title())), group_id=r)
        door = dice.choice(("append", "append", "bot", "dropped", "bot line"))
        if door == "append":
            await w.buf.append(t, where["channel"], r, member(f"m{n}.{i}", who, text, ts=w.clock.now))
        elif door == "bot":
            await w.buf.append(t, c, r, bot(f"{n}.{i}", answered=who, text=text, ts=w.clock.now))
        elif door == "dropped":
            await keep_dropped_author(w.buf, message_id=f"d{n}", author_user_id=who, author_kind=AUTHOR_MEMBER,
                                      text=text, **where)
        else:
            await keep_bot_line(w.buf, message_id=f"b{n}", text=text, answered_user_id=who, **where)
        written[cell].append((text, door.startswith("bot"), who))
        w.clock.now += 1
    wide = HistoryReadLimits(days=9, lines=999, chars=99_999, bot_days=9, bot_lines=999)
    for cell, said in written.items():
        t, c, r = cell
        given = dict(tenant_id=t, channel=c.upper(), group_id=r, keep_history=True, before=w.clock.now, limits=wide,
                     row=lambda line: line.text)
        assert [line.text for line in await room_history(w.buf, **given)] == [text for text, _b, _w in said]
        assert [line.text for line in await room_history(w.buf, bot_only=True, **given)] == [
            text for text, by_bot, _w in said if by_bot]
        for who in ("ana", "bia"):
            assert [line.text for line in await w.store.unread_by_author(*cell, who, limit=999)] == [
                text for text, by_bot, by in said if not by_bot and by == who]
        assert (await room_history_status(w.store, *cell, keep_history=True))["lines"] == len(said)


async def test_turning_one_room_off_leaves_the_same_id_on_the_other_channel():
    here, there = ("acme", "telegram", "r1"), ("acme", "whatsapp", "r1")
    kept, rooms = store(here, there), Switches({here[1:]: True, there[1:]: True})
    for _t, channel, _r in (here, there):
        await kept.keep(row(channel=channel))
    said: list = []
    change = await _set(rooms, kept, False, channel="Telegram", said=said)
    assert (change.ok, change.erased) == (True, 1) and rooms.rooms == {here[1:]: False, there[1:]: True}
    assert said == [("changed", "acme"), ("erase", *here)]
    assert [k[:3] for k in kept._rows] == [there] and await _read(kept, *there) == ["m1"]


async def test_one_room_id_on_two_channels_is_two_passes():
    twin = ("acme", "whatsapp", "r1")
    kept = store(ROOM, twin)
    for at in (ROOM, twin):
        assert await kept.keep(row(channel=at[1])) and await kept.mark_read(*at, "ana", ["m1"], at=500.0) == 1
    assert await kept.passes_since("acme", since=0) == 2


async def test_the_purge_of_a_room_takes_its_id_on_every_channel_from_both_stores():
    w = World(("acme", "telegram", "r1"), ("acme", "whatsapp", "r1"), ("acme", "telegram", "r2"))
    for c, r in (("telegram", "r1"), ("whatsapp", "r1"), ("telegram", "r2")):
        await w.buf.append("acme", c, r, member("m1", "ana", ts=5.0))
    assert await w.buf.purge_room("acme", "r1") == 2
    assert [k[:3] for k in w.store._rows] == [("acme", "telegram", "r2")]


# ── the buffer that also keeps ────────────────────────────────────────────────────────────────────

async def test_a_line_is_kept_only_while_the_deployment_says_so():
    w = World()
    assert await w.buf.append(*HERE, member("m1", "ana", "x 12345678", ts=5.0))
    assert not await w.buf.append(*HERE, member("m1", "ana"))
    await w.buf.append(*HERE, member("m2", "ana", ""))
    for off in (False, 1, "true", None):
        w.on = off
        assert not w.buf.keeping() and await w.buf.append(*HERE, member(f"off-{off}", "ana"))
    assert texts(w.store) == ["x [NUM]"] and w.buf.history is w.store


async def test_a_switch_nobody_can_read_is_off(caplog):
    def broken():
        raise RuntimeError(SECRET)

    w = World(enabled=broken)
    assert await w.buf.append(*HERE, member("m1", "ana")) and texts(w.store) == [] and w.buf.keeping() is False
    assert "op=enabled error=RuntimeError" in caplog.text and "hunter2" not in caplog.text


async def test_the_long_store_never_costs_the_turn(caplog):
    w = World()
    w.buf = KeepingRoomBuffer(w.inner, Broken(), enabled=lambda: True, redact=hide, max_chars=9, clock=w.clock)
    assert await w.buf.append(*HERE, member("m1", "ana", "the text"))
    await keep_bot_line(w.buf, tenant_id="acme", channel="telegram", group_id="r1", message_id="9", text="x")
    assert caplog.text.count("event=group_history_write_failed op=keep error=ConnectionError") == 2
    assert "hunter2" not in caplog.text and "the text" not in caplog.text

    def no_mask(text):
        raise ValueError(text)

    unmasked = World(redact=no_mask)
    assert await unmasked.buf.append(*HERE, member("m1", "ana", "12345678"))
    assert texts(unmasked.store) == [] and "12345678" not in caplog.text


@pytest.mark.parametrize("op, ids", [("purge_author", ("acme", "ana")), ("purge_room", ("acme", "r1")),
                                     ("purge_tenant", ("acme",))])
async def test_a_purge_reaches_both_stores_and_says_when_one_did_not(caplog, op, ids):
    w = World()
    await w.buf.append(*HERE, member("m1", "ana"))
    w.on = False
    assert await getattr(w.buf, op)(*ids) == 1
    assert texts(w.store) == [] and await w.inner.recent(*HERE) == []

    async def filled(**more):
        w = World(**more)
        await w.buf.append(*HERE, member("m1", "ana"))
        return w

    w = await filled()
    w.buf._store = Broken()
    with pytest.raises(RoomPurgeError) as refusal:
        await getattr(w.buf, op)(*ids)
    assert refusal.value.stores == {"history": "ConnectionError"} and "hunter2" not in str(refusal.value)
    assert await w.inner.recent(*HERE) == []

    w = await filled()
    w.buf._inner = Broken()
    with pytest.raises(RoomPurgeError) as refusal:
        await getattr(w.buf, op)(*ids)
    assert refusal.value.stores == {"buffer": "ConnectionError"} and texts(w.store) == []

    w = await filled(swallow_purge_errors=True)
    w.buf._store = Broken()
    assert await getattr(w.buf, op)(*ids) == 1
    assert f"event=group_history_write_failed op={op}" in caplog.text
    w.buf._inner = Broken()
    with pytest.raises(RoomPurgeError) as refusal:
        await getattr(w.buf, op)(*ids)
    assert refusal.value.stores == {"buffer": "ConnectionError"} and refusal.value.__context__ is None

    w = await filled(swallow_purge_errors="yes")
    w.buf._store = Broken()
    with pytest.raises(RoomPurgeError):
        await getattr(w.buf, op)(*ids)


ERASED_BY = {"purge_author": ("acme", "eva"), "purge_room": ("acme", "r1")}


@pytest.mark.parametrize("over", ["memory", "redis"])
@pytest.mark.parametrize("door", ["append", "dropped"])
@pytest.mark.parametrize("op", list(ERASED_BY))
async def test_a_redelivery_after_a_purge_brings_nothing_back(op, door, over):
    w = World()
    if over == "redis":
        inner = RedisRoomBuffer(FakeRedis(w.clock), keys=room_keys(), limits=LIMITS, clock=w.clock)
        w.inner = w.buf._inner = inner
    w.store.set_person("acme", "eva", "Eva")

    async def deliver(message_id="m1"):
        if door == "append":
            return await w.buf.append(*HERE, member(message_id, "eva", "the text", ts=w.clock.now))
        return await keep_dropped_author(w.buf, tenant_id="acme", channel="telegram", group_id="r1",
                                         message_id=message_id, author_user_id="eva",
                                         author_kind=AUTHOR_UNREGISTERED, text="the text")

    await deliver()
    await deliver()
    assert texts(w.store) == ["the text"]
    await getattr(w.buf, op)(*ERASED_BY[op])
    for _ in range(3):
        w.clock.now += LIMITS.lines_ttl_s // 4
        await deliver()
    assert texts(w.store) == [] and await w.inner.recent(*HERE) == []
    await deliver("m2")                                          # what they say next is theirs to keep
    assert texts(w.store) == ["the text"]


async def test_the_bots_own_line_is_stored_whatever_the_buffer_claimed():
    """An audio leaves its id in the buffer, with no text, and its words only here."""
    w = World()
    await record_bot_send(w.buf, *HERE, sent=SendResult(True, ["9"]), text="", bot_label="b", clock=w.clock)
    await keep_bot_line(w.buf, tenant_id="acme", channel="telegram", group_id="r1", message_id="bot:9",
                        text="[audio] hi")
    assert texts(w.store) == ["[audio] hi"]


async def test_a_line_whose_claim_nobody_can_ask_for_is_not_kept(caplog):
    w = World()
    w.buf._inner = Broken()
    await keep_dropped_author(w.buf, tenant_id="acme", channel="telegram", group_id="r1", message_id="m1",
                              author_user_id="eva", author_kind=AUTHOR_UNREGISTERED, text="the text")
    assert texts(w.store) == [] and "op=keep error=ConnectionError" in caplog.text


async def test_every_other_method_is_the_inner_buffers():
    w = World()
    assert await w.buf.claim(*HERE, "m0") and not await w.inner.claim(*HERE, "m0")
    await w.buf.append(*HERE, bot("9"))
    assert await w.buf.recent(*HERE, limit=1) == await w.inner.recent(*HERE)
    assert await w.buf.is_bot_message(*HERE, "9") and await w.buf.bot_sent_within(*HERE, 5)
    for _ in range(LIMITS.offtopic_hits):
        await w.buf.note_offtopic(*HERE, "ana")
        await w.buf.note_dm_offtopic("acme", "telegram", "bia")
    assert await w.buf.is_muted(*HERE, "ana") and await w.buf.is_dm_muted("acme", "telegram", "bia")
    assert not await w.buf.is_muted(*HERE, "bia") and not await w.buf.is_dm_muted("acme", "telegram", "ana")
    await w.buf.put_slot("riddle", *HERE, "ana", "v", ttl_s=5)
    assert await w.buf.take_slot("riddle", *HERE, "ana") == "v"


async def test_the_lines_the_room_never_heard():
    w = World()
    said = dict(tenant_id="acme", channel="telegram", group_id="r1")
    await keep_dropped_author(w.buf, message_id="m1", author_user_id="eva", author_kind=AUTHOR_UNREGISTERED,
                              text="x 12345678", **said)
    await keep_dropped_author(w.buf, message_id="m2", author_user_id="", author_kind=AUTHOR_UNREGISTERED,
                              text="nobody", **said)
    await keep_bot_line(w.buf, message_id="9", text="[audio] hi", answered_user_id="ana", **said)
    await keep_bot_line(w.buf, message_id="8", text="[poll] a?", answered_user_id=None, **said)
    await keep_bot_line(w.buf, message_id="", text="no id", **said)
    await keep_bot_line(w.buf, message_id="10", text="", **said)
    for none in (None, w.inner):
        await keep_bot_line(none, message_id="11", text="x", **said)
        await keep_dropped_author(none, message_id="m3", author_user_id="eva", author_kind="x", text="x", **said)
    w.on = False
    await keep_bot_line(w.buf, message_id="12", text="x", **said)
    assert list(w.store._rows.values()) == [
        HistoryLine("acme", "r1", "m1", "telegram", "eva", AUTHOR_UNREGISTERED, "x [NUM]", w.clock.now),
        HistoryLine("acme", "r1", "9", "telegram", "", AUTHOR_BOT, "[audio] hi", w.clock.now, "ana"),
        HistoryLine("acme", "r1", "8", "telegram", "", AUTHOR_BOT, "[poll] a?", w.clock.now, "")]
    assert await w.inner.recent(*HERE) == []


# ── reading ───────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("bad", [0, -1, None, True, float("nan")], ids=lambda v: repr(v))
@pytest.mark.parametrize("name", ["days", "lines", "chars", "bot_days", "bot_lines"])
def test_every_limit_of_a_read_is_above_zero(name, bad):
    with pytest.raises(ValueError, match=name):
        HistoryReadLimits(**{**dict(days=1, lines=1, chars=1, bot_days=1, bot_lines=1), name: bad})


async def test_the_older_conversation_and_its_ceilings(caplog):
    w = World()
    now = w.clock.now
    for i, at in enumerate([now - 8 * DAY, now - 7 * DAY, now - 50, now - 40, now - 30, now - 20, now]):
        await w.buf.append(*HERE, member(f"m{i}", "ana", f"text {i}", ts=at))
    await w.buf.append(*HERE, bot("1", ts=now - 14 * DAY))
    await w.buf.append(*HERE, bot("2", ts=now - 14 * DAY - 1))

    async def read(buf=w.buf, keep=True, **more):
        given = {**dict(before=now, limits=READ, row=lambda line: line.text), **more}
        return [x.message_id for x in await room_history(buf, tenant_id="acme", channel="telegram", group_id="r1",
                                                         keep_history=keep, **given)]

    assert await read() == ["m2", "m3", "m4", "m5"]                              # four lines at the most
    assert await read(before=now - 20) == ["m1", "m2", "m3", "m4"]               # seven days, both ends exact
    assert await read(row=lambda line: "x" * 19) == ["m4", "m5"]                 # forty characters with the breaks
    assert await read(row=lambda line: "x" * 20) == ["m5"]
    assert await read(row=lambda line: "x" * 40) == []
    assert await read(bot_only=True, row=None) == ["bot:1"]
    assert await read(keep=1) == [] == await read(keep=False)
    assert await read(buf=w.inner) == [] == await read(buf=None)
    w.on = False
    assert await read() == []
    w.on = True
    assert await read(row=lambda line: 1 / 0) == []
    assert "event=group_history_read_failed op=read error=ZeroDivisionError" in caplog.text
    where = dict(tenant_id="acme", channel="telegram", group_id="r1", before=now, limits=READ)
    caplog.clear()
    with pytest.raises(ZeroDivisionError):
        await read_room_history(w.buf, keep_history=True, row=lambda line: 1 / 0, **where)
    assert await read_room_history(w.buf, keep_history=None, row=lambda line: 1 / 0, **where) == []
    assert caplog.records == []
    assert await read(row=lambda line: line.text if line.message_id == "m5" else None) == []   # and not half of it


def test_does_the_bot_say_it_again():
    lines = [bot("1", text="blue house garden pool"), member("m", "ana", "red car")]

    def again(text, overlap=0.5):
        return repeats_a_bot_line(text, lines, content_words=str.split, overlap=overlap)

    assert again("blue house") and again("blue car") and not again("blue car fast")
    assert not again("red car") and not again("")
    assert again("blue house garden pool", 1) and not again("blue house garden car", 1)
    for bad in (0, -1, 1.01, None, True, float("nan")):
        with pytest.raises(ValueError, match="overlap"):
            again("blue", bad)


# ── the switch, and the erasure ───────────────────────────────────────────────────────────────────

class Switches:
    """The host's own table of rooms: ``{(channel, id): keep_history}`` of one tenant."""

    def __init__(self, rooms):
        self.rooms, self.patches, self.asked, self.gone = dict(rooms), [], [], False

    async def list_groups(self, tenant_id):
        self.asked.append(tenant_id)
        return [SimpleNamespace(channel=c, group_id=r, keep_history=on)
                for (c, r), on in self.rooms.items()] * (tenant_id == "acme")

    async def update_policy(self, tenant_id, channel, group_id, patch):
        self.patches.append((tenant_id, channel, group_id, patch))
        self.rooms.update({(channel, group_id): patch["keep_history"]})
        return None if self.gone else SimpleNamespace(keep_history=patch["keep_history"])


R1, R2 = ("telegram", "r1"), ("telegram", "r2")


async def _set(rooms, kept, on, *, room="r1", channel="telegram", tenant="acme", said=None, **more):
    said = [] if said is None else said

    async def erase(*ids):
        said.append(("erase", *ids))

    given = {**dict(available=True, erasers={"notes": erase}, on_changed=lambda t: said.append(("changed", t))), **more}
    return await set_room_history(rooms, kept, tenant, channel, room, on, **given)


async def test_turning_it_off_erases_that_room_and_no_other():
    kept, rooms, said = store(ROOM, ("acme", *R2)), Switches({R1: False, R2: True}), []
    assert await _set(rooms, kept, True, said=said) == RoomHistoryChange(True, "", False, True, 0)
    await kept.keep(row())
    await kept.keep(row(room="r2"))
    assert said == [("changed", "acme")]
    assert await _set(rooms, kept, False, said=said) == RoomHistoryChange(True, "", True, False, 1)
    assert said == [("changed", "acme")] * 2 + [("erase", *ROOM)]
    assert [k[2] for k in kept._rows] == ["r2"]
    assert (await _set(rooms, None, False)).erased is None


async def test_what_the_switch_refuses_and_nothing_moved():
    kept, rooms = store(), Switches({R1: True})
    await kept.keep(row())
    for on in ("off", 0, 1, None):
        assert await _set(rooms, kept, on) == RoomHistoryChange(False, KEEP_HISTORY_INVALID)
    for available in (False, 1, None):
        assert await _set(rooms, kept, False, available=available) == RoomHistoryChange(False, HISTORY_UNAVAILABLE)
    assert rooms.asked == []
    for where in (dict(room=""), dict(tenant=""), dict(channel=""), dict(channel=None)):
        assert await _set(rooms, kept, False, **where) == RoomHistoryChange(False, GROUP_NOT_FOUND)
    assert rooms.asked == []
    for where in (dict(room="r9"), dict(tenant="globex"), dict(channel="whatsapp")):
        assert await _set(rooms, kept, False, **where) == RoomHistoryChange(False, GROUP_NOT_FOUND)
    assert rooms.patches == [] and len(kept._rows) == 1
    rooms.gone = True
    assert await _set(rooms, kept, False) == RoomHistoryChange(False, GROUP_NOT_FOUND)
    assert len(kept._rows) == 1


async def test_an_erasure_that_failed_is_raised_after_the_switch_was_told():
    said = []
    with pytest.raises(RoomPurgeError) as refusal:
        await _set(Switches({R1: True}), Broken(), False, said=said)
    assert refusal.value.stores == {"history": "ConnectionError"}
    assert said == [("changed", "acme"), ("erase", *ROOM)]

    def broken(tenant_id):
        raise RuntimeError(SECRET)

    kept = store()
    await kept.keep(row())
    with pytest.raises(RuntimeError):
        await _set(Switches({R1: True}), kept, False, on_changed=broken)
    assert kept._rows == {}


async def test_every_eraser_is_tried():
    done = []

    async def good(*ids):
        done.append(ids)

    kept = store()
    await kept.keep(row())
    with pytest.raises(RoomPurgeError) as refusal:
        await erase_room_history(kept, *ROOM, erasers={"topics": Broken().erase, "notes": good})
    assert refusal.value.stores == {"topics": "ConnectionError"} and done == [ROOM] and kept._rows == {}
    assert await erase_room_history(kept, *ROOM, erasers={}) == 0
    assert await erase_room_history(None, *ROOM, erasers={"notes": good}) is None
    for where in (("", *R1), ("acme", "telegram", ""), ("acme", "", "r1"), ("acme", None, "r1")):
        with pytest.raises(RoomKeyError):
            await erase_room_history(kept, *where, erasers={"notes": good})
    assert done == [ROOM] * 2


async def test_a_count_nobody_could_make_is_not_a_zero(caplog):
    kept = store()
    await kept.keep(row(at=5.0))
    assert await room_history_status(kept, *ROOM, keep_history=True) == {"keep_history": True, "lines": 1, "since": 5.0}
    for none in (None, Broken()):
        assert await room_history_status(none, *ROOM, keep_history=0) == {
            "keep_history": False, "lines": None, "since": None}
    assert "op=status error=ConnectionError" in caplog.text and "hunter2" not in caplog.text
