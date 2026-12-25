"""Which rooms are open, who may call the bot, and what a turn may see spent: `cogno_gateway.groups.door`.

Everything here is invented. The rule of the file: whatever is not known answers no."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections import namedtuple
from decimal import Decimal
from types import MappingProxyType, SimpleNamespace

import pytest

from cogno_gateway.groups import door as doors
from cogno_gateway.groups.door import (GroupDoor, GroupTurn, author_marks_allow, engage_session_id,
                                       is_admin_class, is_spontaneous, reply_may_call, room_is_open,
                                       room_lock_key, room_spend_allows, spend_share, triggered)
from cogno_gateway.groups.registry import (Group, InMemoryGroupStore, invalidate_doors,
                                           record_room_from_message)
from cogno_gateway.types import InboundMessage

T, OTHER, ROOM = "tenant-a", "tenant-b", "room-5"
OPEN = Group(T, ROOM, enabled=True, daily_budget_set=True, daily_budget_brl=8.0, persona_id="GUIDE")
NOT_TRUE = [False, None, 0, 1, "true", "on", [True]]


class _Store:
    """The rooms, a count of the reads, and what happens in the middle of one."""

    def __init__(self, *rows, fails=False):
        self.rows, self.fails, self.reads, self.meanwhile = list(rows), fails, 0, None

    async def list_groups(self, tenant_id):
        self.reads += 1
        rows = list(self.rows)
        if self.meanwhile is not None:
            self.meanwhile()
        if self.fails:
            raise RuntimeError("dsn=secret")
        return rows


# ── the room ──────────────────────────────────────────────────────────────────────────────────

def test_a_room_is_open_when_all_of_it_holds():
    assert room_is_open(OPEN) is True
    assert room_is_open(dataclasses.replace(OPEN, trigger="mention")) is True
    assert room_is_open(None) is False and room_is_open(Group(T, ROOM)) is False
    for trigger in ("keyword", "all", "", "MENTION", None):
        assert room_is_open(dataclasses.replace(OPEN, trigger=trigger)) is False, trigger
    for value in NOT_TRUE:
        assert room_is_open(dataclasses.replace(OPEN, enabled=value)) is False, value
        assert room_is_open(dataclasses.replace(OPEN, daily_budget_set=value)) is False, value


def _msg(**fields):
    return SimpleNamespace(**fields)


def test_a_mention_calls_the_bot_and_a_reply_only_where_the_room_says_so():
    mention = dataclasses.replace(OPEN, trigger="mention", bot_lid="9@lid")
    either = dataclasses.replace(OPEN, bot_lid="9@lid")
    for group in (mention, either):
        assert triggered(group, _msg(mentions_bot=True)) is True
        assert triggered(group, _msg(mentioned_ids=("1@lid", "9@lid"))) is True
        assert triggered(group, _msg(mentioned_ids=["9@lid"])) is True
        assert triggered(group, _msg(mentioned_ids=("1@lid",))) is False
        assert triggered(group, _msg()) is False
    assert triggered(either, _msg(reply_to_bot=True)) is True
    assert triggered(mention, _msg(reply_to_bot=True)) is False
    for trigger in ("all", "keyword", "", None):
        shut = dataclasses.replace(either, trigger=trigger)
        assert triggered(shut, _msg(mentions_bot=True, reply_to_bot=True)) is False


def test_what_only_looks_like_a_call_is_not_one():
    either = dataclasses.replace(OPEN, bot_lid="9@lid")
    for value in (1, "true", None):
        assert triggered(either, _msg(mentions_bot=value, reply_to_bot=value)) is False
    assert triggered(either, _msg(mentioned_ids="19@lid")) is False          # text is not a list of ids
    assert triggered(either, _msg(mentioned_ids=None)) is False
    for lid in ("", " ", None):                                              # no id kept: a mention is deaf
        assert triggered(dataclasses.replace(OPEN, bot_lid=lid), _msg(mentioned_ids=("", " ", None))) is False


def test_a_message_another_bot_wrote_calls_nobody():
    for trigger in ("mention", "mention_or_reply"):
        group = dataclasses.replace(OPEN, trigger=trigger, bot_lid="9@lid")
        for call in ({"mentions_bot": True}, {"mentioned_ids": ("9@lid",)},
                     {"mentions_bot": True, "reply_to_bot": True}):
            assert triggered(group, _msg(author_is_bot=False, **call)) is True
            for value in (True, None, 1, 0, "false"):                   # and who cannot be told is one
                assert triggered(group, _msg(author_is_bot=value, **call)) is False, value
    reply = {"channel": "telegram", "sender": ROOM, "conversation_id": ROOM, "text": "hello", "reply_to_bot": True}
    assert triggered(OPEN, InboundMessage(author="7", **reply)) is True
    assert triggered(OPEN, InboundMessage(author="8", author_is_bot=True, **reply)) is False


def test_when_a_reply_could_be_the_only_call():
    assert reply_may_call(OPEN, _msg()) is True
    assert reply_may_call(OPEN, _msg(mentions_bot=True)) is False
    assert reply_may_call(dataclasses.replace(OPEN, trigger="mention"), _msg()) is False


# ── the author, and the persona ───────────────────────────────────────────────────────────────

def _person(*marks):
    return SimpleNamespace(allowed_personas=marks)


def test_an_author_calls_the_personas_they_are_marked_for():
    assert author_marks_allow(_person("GUIDE", "TUTOR"), " guide ") is True
    assert author_marks_allow(_person(" tutor "), "TUTOR") is True
    assert author_marks_allow(_person("TUTOR"), "GUIDE") is False
    assert author_marks_allow(_person("TUTOR"), "GUIDE", unmarked_reaches_any=True,
                              room_without_persona_is_open=True) is False


@pytest.mark.parametrize("author", [_person(), _person("", " "), SimpleNamespace(),
                                    SimpleNamespace(allowed_personas=None)],
                         ids=["none", "blanks", "absent", "null"])
def test_an_author_nobody_marked_calls_nobody_unless_the_application_says_so(author):
    assert author_marks_allow(author, "GUIDE") is False
    assert author_marks_allow(author, "GUIDE", unmarked_reaches_any=True) is True
    for value in NOT_TRUE:
        assert author_marks_allow(author, "GUIDE", unmarked_reaches_any=value) is False, value


def test_a_room_with_no_persona_is_called_only_when_the_application_says_so():
    for persona in ("", "  ", None):
        assert author_marks_allow(_person("GUIDE"), persona) is False
        assert author_marks_allow(_person(), persona, unmarked_reaches_any=True) is False
        assert author_marks_allow(_person(), persona, room_without_persona_is_open=True) is True
        for value in NOT_TRUE:
            assert author_marks_allow(_person(), persona, room_without_persona_is_open=value) is False


@pytest.mark.parametrize("marks", ["GUIDE", "", 5, object()], ids=["text", "empty-text", "number", "object"])
def test_marks_nobody_can_read_allow_nothing_and_nobody_is_nobody(marks):
    options = {"unmarked_reaches_any": True}
    assert author_marks_allow(SimpleNamespace(allowed_personas=marks), "GUIDE", **options) is False
    assert author_marks_allow(None, "GUIDE", **options) is False
    assert author_marks_allow(None, "", room_without_persona_is_open=True) is False


def test_the_personas_no_room_may_run():
    admin = frozenset({"KEEPER"})
    assert is_admin_class(" keeper ", admin_personas=admin) is True
    assert is_admin_class("GUIDE", admin_personas=admin) is False
    assert is_admin_class(None, admin_personas=admin) is False          # there is no such persona to run
    assert is_admin_class("GUIDE", SimpleNamespace(admin_only=True), admin_personas=admin) is True
    assert is_admin_class("GUIDE", SimpleNamespace(admin_only=False), admin_personas=admin) is False
    assert is_admin_class("GUIDE", SimpleNamespace(), admin_personas=()) is False
    assert is_admin_class("KEEPER", SimpleNamespace(admin_only=False), admin_personas=admin) is True
    for unsure in (None, 1, "false", 0):
        assert is_admin_class("GUIDE", SimpleNamespace(admin_only=unsure), admin_personas=admin) is True
    for unreadable in (None, "KEEPER", 5):
        assert is_admin_class("GUIDE", admin_personas=unreadable) is True


class _Row:
    """A driver's row: read by its keys, and neither a dictionary nor an object with the columns on it."""

    def __init__(self, **columns):
        self._columns = columns

    def keys(self):
        return list(self._columns)

    def __getitem__(self, name):
        return self._columns[name]


class _Broken:
    @property
    def admin_only(self):
        raise RuntimeError("the catalogue is down")


class _BrokenRow(_Row):
    def __getitem__(self, name):
        raise RuntimeError("the catalogue is down")


@pytest.mark.parametrize("entry", [dict, _Row, MappingProxyType, SimpleNamespace],
                         ids=["dictionary", "row", "read-only-mapping", "object"])
def test_an_entry_is_read_by_its_key_or_by_its_attribute(entry):
    def told(**fields):
        spec = entry(fields) if entry is MappingProxyType else entry(**fields)
        return is_admin_class("GUIDE", spec, admin_personas={"KEEPER"})
    assert told(admin_only=True) is True
    assert told(admin_only=False) is False and told(label="Guide") is False and told() is False
    for unsure in (None, 1, 0, "false", ""):
        assert told(admin_only=unsure) is True, unsure


@pytest.mark.parametrize("entry", ["admin_only", "", b"x", 0, 5, 1.5, True, False, ["admin_only"], ("x",), {"x"},
                                   frozenset(), _Broken(), _BrokenRow(admin_only=False)],
                         ids=["text", "empty-text", "bytes", "zero", "number", "fraction", "true", "false", "list",
                              "tuple", "set", "frozen-set", "raises", "row-raises"])
def test_an_entry_nobody_can_read_keeps_its_persona_out_of_the_rooms(entry):
    assert is_admin_class("GUIDE", entry, admin_personas=()) is True


def test_an_entry_that_is_a_named_tuple_is_read_by_its_field():
    entry = namedtuple("Entry", "label admin_only")
    assert is_admin_class("GUIDE", entry("Guide", False), admin_personas=()) is False
    assert is_admin_class("GUIDE", entry("Guide", True), admin_personas=()) is True


def test_an_object_that_also_has_keys_is_read_by_its_attribute():
    for keys in ((), ("admin_only",), lambda: ["admin_only"]):
        assert is_admin_class("GUIDE", SimpleNamespace(admin_only=False, keys=keys), admin_personas=()) is False
        assert is_admin_class("GUIDE", SimpleNamespace(admin_only=True, keys=keys), admin_personas=()) is True


# ── the door ──────────────────────────────────────────────────────────────────────────────────

async def test_the_door_is_open_for_an_open_room_of_the_tenant_alone():
    shut = dataclasses.replace(OPEN, group_id="shut", enabled=False)
    theirs = dataclasses.replace(OPEN, tenant_id=OTHER, group_id="theirs")
    nameless = [dataclasses.replace(OPEN, group_id=blank) for blank in ("", " ", None)]
    door = GroupDoor(_Store(OPEN, shut, theirs, *nameless), flag=True)
    assert await door.room(T, ROOM) == OPEN
    for room in ("shut", "unheard-of", "theirs", "", " ", None, 5):
        assert await door.room(T, room) is None, room
    assert await door.known_fresh(T, "shut") is True
    assert await door.known_fresh(T, "theirs") is False                 # a row of another tenant


async def test_a_tenant_with_no_name_has_no_rooms():
    for tenant in ("", " ", None):
        store = _Store(dataclasses.replace(OPEN, tenant_id=tenant))
        assert await GroupDoor(store, flag=True).room(tenant, ROOM) is None and store.reads == 0


async def test_the_switch_is_the_literal_true_and_is_read_at_every_message(caplog):
    for value in NOT_TRUE:
        store = _Store(OPEN)
        assert await GroupDoor(store, flag=value).room(T, ROOM) is None
        assert await GroupDoor(store, flag=lambda v=value: v).room(T, ROOM) is None
        assert store.reads == 0
    now = [True]
    door = GroupDoor(_Store(OPEN), flag=lambda: now[0], cache_s=60)
    assert await door.room(T, ROOM) == OPEN
    now[0] = False
    assert await door.room(T, ROOM) is None

    def _breaks():
        raise RuntimeError("where the switch is kept")
    assert await GroupDoor(_Store(OPEN), flag=_breaks).room(T, ROOM) is None
    assert [r.getMessage() for r in caplog.records] == ["event=group_door_flag_failed error=RuntimeError"]


async def test_a_store_that_cannot_answer_shuts_the_door(caplog):
    door = GroupDoor(_Store(OPEN, fails=True), flag=True)
    assert await door.room(T, ROOM) is None and await door.known_fresh(T, ROOM) is None
    assert {r.getMessage() for r in caplog.records} == {
        "event=group_door_store_failed error=RuntimeError"}
    none = GroupDoor(None, flag=True)
    said = len(caplog.records)
    assert await none.room(T, ROOM) is None and await none.known_fresh(T, ROOM) is None
    assert len(caplog.records) == said                                  # no store is not one that failed

    class _Shapeless:
        async def list_groups(self, tenant_id):
            return None
    assert await GroupDoor(_Shapeless(), flag=True).room(T, ROOM) is None


async def test_with_no_cache_every_message_reads_the_store_once():
    store = _Store(OPEN)
    door = GroupDoor(store, flag=True)
    for reads in (1, 2, 3):
        assert await door.room(T, ROOM) == OPEN and store.reads == reads
    assert await door.room(T, "unheard-of") is None and store.reads == 4        # shut: still one read
    assert door.known(T, ROOM) is False                                         # nothing is held


async def test_an_open_room_is_trusted_for_the_cache_and_a_shut_one_for_the_recheck():
    now, store = [100.0], _Store(OPEN)
    door = GroupDoor(store, flag=True, cache_s=30.0, recheck_s=2.0, clock=lambda: now[0])
    assert door.known(T, ROOM) is False
    assert await door.room(T, ROOM) == OPEN and door.known(T, ROOM) is True
    assert door.known(T, "unheard-of") is False and door.known(OTHER, ROOM) is False
    now[0] = 129.9
    assert await door.room(T, ROOM) == OPEN and store.reads == 1
    now[0] = 130.0
    assert door.known(T, ROOM) is False
    assert await door.room(T, ROOM) == OPEN and store.reads == 2
    # a room somebody opens now is heard within the recheck, not the whole cache
    late = dataclasses.replace(OPEN, group_id="late")
    assert await door.room(T, "late") is None and store.reads == 2
    store.rows.append(late)
    now[0] = 131.9
    assert await door.room(T, "late") is None and store.reads == 2
    now[0] = 132.0
    assert await door.room(T, "late") == late and store.reads == 3
    # and one that is shut again while the store does not answer stays shut
    store.fails = True
    now[0] = 135.0
    assert await door.room(T, "unheard-of") is None and store.reads == 4
    assert await door.room(T, ROOM) == OPEN and store.reads == 4                # held, and still trusted
    now[0] = 162.0
    assert await door.room(T, ROOM) is None


async def test_a_shut_room_is_read_again_at_every_message_unless_a_recheck_is_given():
    store = _Store(dataclasses.replace(OPEN, enabled=False))
    door = GroupDoor(store, flag=True, cache_s=30.0, clock=lambda: 0.0)
    assert await door.room(T, ROOM) is None
    store.rows = [OPEN]
    assert await door.room(T, ROOM) == OPEN and store.reads == 2        # heard at the very next one
    assert await door.room(T, ROOM) == OPEN and store.reads == 2


async def test_known_fresh_fills_the_cache_the_next_question_uses():
    now, store = [0.0], _Store(OPEN)
    door = GroupDoor(store, flag=True, cache_s=30.0, clock=lambda: now[0])
    assert await door.known_fresh(T, ROOM) is True and await door.known_fresh(T, "other") is False
    assert await door.room(T, ROOM) == OPEN and store.reads == 1
    now[0] = 30.0
    assert await door.known_fresh(T, ROOM) is True and store.reads == 2


@pytest.mark.parametrize("seconds", [-1, float("nan"), float("inf"), None, True, "30", 10 ** 400], ids=[
    "negative", "nan", "infinity", "none", "bool", "text", "huge"])
def test_a_cache_time_that_never_ends_is_refused_at_once(seconds):
    with pytest.raises(ValueError):
        GroupDoor(None, flag=True, cache_s=seconds)
    with pytest.raises(ValueError):
        GroupDoor(None, flag=True, recheck_s=seconds)


async def test_every_door_of_the_process_forgets_a_tenant_at_once_and_only_that_one():
    ours, theirs = OPEN, dataclasses.replace(OPEN, tenant_id=OTHER)
    store = InMemoryGroupStore()
    store.put_policy(ours)
    store.put_policy(theirs)
    pair = [GroupDoor(store, flag=True, cache_s=1e9, recheck_s=1e9) for _ in range(2)]
    for door in pair:
        assert await door.room(T, ROOM) == ours and await door.room(OTHER, ROOM) == theirs
    await store.delete(T, ROOM)
    await store.delete(OTHER, ROOM)
    assert invalidate_doors(T) >= 2
    for door in pair:
        assert await door.room(T, ROOM) is None
        assert await door.room(OTHER, ROOM) == theirs                   # nobody said that one changed


async def test_a_door_that_heard_a_number_forgets_the_same_tenant_said_as_text():
    for held_as, closed_as in ((7, "7"), ("7", 7)):
        store = _Store(dataclasses.replace(OPEN, tenant_id="7", group_id="-100900"))
        door = GroupDoor(store, flag=True, cache_s=1e9, recheck_s=1e9)
        assert await door.room(held_as, -100900) is not None and await door.room(held_as, "-100900") is not None
        assert door.known(closed_as, -100900) is True and await door.known_fresh(closed_as, -100900) is True
        assert store.reads == 1                                         # one tenant, held once
        store.rows = []
        invalidate_doors(closed_as)
        assert await door.room(held_as, -100900) is None                # shut at the next message


async def test_a_read_that_crosses_the_closing_of_a_room_never_leaves_it_open():
    store = _Store(OPEN)
    door = GroupDoor(store, flag=True, cache_s=1e9, recheck_s=1e9)

    def _closed_while_reading():
        store.rows, store.meanwhile = [dataclasses.replace(OPEN, enabled=False)], None
        invalidate_doors(T)
    store.meanwhile = _closed_while_reading
    assert await door.room(T, ROOM) is None and store.reads == 2
    assert await door.room(T, ROOM) is None

    # a tenant written at every single read: the asking ends, the last answer is given and none of it is held
    store.rows, store.meanwhile = [OPEN], lambda: invalidate_doors(T)
    door.invalidate(T)
    before = store.reads
    assert await door.room(T, ROOM) == OPEN and store.reads == before + 3
    assert door.known(T, ROOM) is False
    assert await door.known_fresh(T, ROOM) is True and store.reads == before + 6

    # and it is the LAST one: a room closed during the first of those reads is shut in the answer
    def _closed_then_written():
        store.rows = [dataclasses.replace(OPEN, enabled=False)]
        invalidate_doors(T)
    store.meanwhile = _closed_then_written
    assert await door.room(T, ROOM) is None and store.reads == before + 9


async def test_rooms_that_register_together_never_silence_the_one_that_is_open():
    class _Slow(InMemoryGroupStore):
        async def list_groups(self, tenant_id):
            rows = await super().list_groups(tenant_id)
            await asyncio.sleep(0)
            return rows

    store = _Slow()
    store.put_policy(OPEN)
    door = GroupDoor(store, flag=True, cache_s=30.0, recheck_s=2.0, clock=lambda: 0.0)

    async def _born(n):
        for _ in range(n):
            await asyncio.sleep(0)
        first = SimpleNamespace(conversation_id=f"new-{n}", channel="whatsapp")
        return await record_room_from_message(store, T, first, flag=True)

    async def _asks(n):
        for _ in range(n):
            await asyncio.sleep(0)
        return await door.room(T, ROOM), await door.room(T, f"new-{n}")

    said = await asyncio.gather(*(_born(n) for n in range(40)), *(_asks(n) for n in range(40)))
    assert said[:40] == ["registered"] * 40
    assert [room for room, _new in said[40:]] == [OPEN] * 40
    assert [new for _room, new in said[40:]] == [None] * 40             # and what is new is closed


async def test_a_door_nobody_uses_is_not_kept_alive():
    import gc
    door = GroupDoor(None, flag=True)
    held = invalidate_doors(T)
    del door
    gc.collect()
    assert invalidate_doors(T) < held


# ── the room's money ──────────────────────────────────────────────────────────────────────────

class _Ledger:
    def __init__(self, spent):
        self.spent, self.asked = spent, []

    async def __call__(self, *, tenant_id, session_prefix):
        self.asked.append((tenant_id, session_prefix))
        if isinstance(self.spent, Exception):
            raise self.spent
        return self.spent


async def _may(spent, *, cap=8.0, group=OPEN, prefix="a:r:", **more):
    ledger = _Ledger(spent)
    row = dataclasses.replace(group, daily_budget_brl=cap)
    return await room_spend_allows(ledger, row, session_prefix=prefix, **more), ledger.asked


async def test_the_cap_is_compared_with_what_the_rooms_sessions_spent():
    for spent, answer in ((0, True), (7.99, True), (Decimal("7.99"), True), (8.0, False), (900, False)):
        assert await _may(spent) == (answer, [(T, "a:r:")]), spent
    assert (await _may(1, cap=Decimal("1.5")))[0] is True
    assert (await _may(1, cap=1))[0] is False and (await _may(0.5, cap=1))[0] is True
    assert (await _may(0.001, cap=0.01))[0] is True                     # a small cap is still a cap


async def test_a_share_is_a_fraction_of_the_whole_rooms_cap():
    assert (await _may(1.99, share=0.25))[0] is True and (await _may(2.0, share=0.25))[0] is False
    for share in (0, -0.5, 1.01, 2, float("nan"), float("inf"), None, True, "1", 10 ** 400):
        assert await _may(0, share=share) == (False, []), share


@pytest.mark.parametrize("cap", [0, 0.0, -0.01, -900, Decimal(0)], ids=str)
async def test_a_cap_of_zero_or_below_is_reached_unless_it_means_no_limit(cap):
    assert await _may(0, cap=cap) == (False, [])
    assert await _may(1e9, cap=cap, non_positive_cap_is_unlimited=True) == (True, [])
    for value in NOT_TRUE:
        assert await _may(0, cap=cap, non_positive_cap_is_unlimited=value) == (False, []), value
    unfilled = dataclasses.replace(OPEN, daily_budget_set=False)
    assert await _may(0, cap=cap, group=unfilled, non_positive_cap_is_unlimited=True) == (False, [])


@pytest.mark.parametrize("cap", [float("inf"), -float("inf"), float("nan"), None, "", "8", True, 10 ** 400,
                                 Decimal("Infinity"), Decimal("sNaN"), object()],
                         ids=["infinity", "minus-infinity", "nan", "none", "blank", "text", "bool", "huge",
                              "decimal-infinity", "decimal-nan", "object"])
async def test_a_cap_that_is_not_a_number_is_never_no_limit(cap):
    assert await _may(0, cap=cap) == (False, [])
    assert await _may(0, cap=cap, non_positive_cap_is_unlimited=True) == (False, [])


@pytest.mark.parametrize("spent", [None, -0.01, float("nan"), float("inf"), "0", False, 10 ** 400,
                                   RuntimeError("dsn=secret")],
                         ids=["none", "negative", "nan", "infinity", "text", "bool", "huge", "raised"])
async def test_a_spend_nobody_can_read_reaches_the_cap(spent, caplog):
    assert (await _may(spent))[0] is False
    [line] = [r.getMessage() for r in caplog.records]
    assert line in ("event=group_budget_unreadable reason=spend_not_an_amount",
                    "event=group_budget_unreadable reason=reader_failed error=RuntimeError")


async def test_no_ledger_no_tenant_no_prefix_and_no_cap_filled_in(caplog):
    assert await room_spend_allows(None, OPEN, session_prefix="a:r:") is False
    assert await room_spend_allows(lambda **_k: 0, OPEN, session_prefix="a:r:") is False
    for prefix in ("", " ", None):
        assert await _may(0, prefix=prefix) == (False, []), prefix
    assert await _may(0, group=dataclasses.replace(OPEN, tenant_id="")) == (False, [])
    for value in NOT_TRUE:
        assert await _may(0, group=dataclasses.replace(OPEN, daily_budget_set=value)) == (False, []), value
    assert all(T not in r.getMessage() and "a:r:" not in r.getMessage() for r in caplog.records)


async def test_each_thing_that_cannot_be_compared_is_said_by_its_own_reason(caplog):
    async def _why(reader, group=OPEN, prefix="a:r:", **more):
        caplog.clear()
        assert await room_spend_allows(reader, group, session_prefix=prefix, **more) is False
        [line] = caplog.messages
        return line.removeprefix("event=group_budget_unreadable reason=")

    def capped(cap):
        return dataclasses.replace(OPEN, daily_budget_brl=cap)
    ledger = _Ledger(0)
    assert await _why(ledger, capped(None)) == "cap_not_a_number"
    assert await _why(ledger, capped(0)) == "cap_not_positive"
    assert await _why(ledger, share=0) == "share_not_a_fraction"
    assert await _why(ledger, prefix="") == "no_scope"
    assert await _why(None) == "no_reader"
    assert ledger.asked == []                                           # none of these asked the ledger
    assert await _why(_Ledger(-1)) == "spend_not_an_amount"
    assert await _why(_Ledger(KeyError("x"))) == "reader_failed error=KeyError"


async def test_a_reached_cap_is_the_callers_to_say(caplog):
    with caplog.at_level(logging.DEBUG, logger="cogno_gateway"):
        assert (await _may(8.0))[0] is False and (await _may(1.0))[0] is True
    assert caplog.records == []


# ── the turn ──────────────────────────────────────────────────────────────────────────────────

WRITES = dataclasses.replace(OPEN, write_enabled=True)


def _turn(group=WRITES, **more):
    return GroupTurn(room=ROOM, persona_id="GUIDE", session_prefix="a:r:", group=group, **more)


def test_a_turn_a_member_called_keeps_the_room_as_it_is():
    turn = _turn(mode="asked", called_mode="asked")
    assert is_spontaneous(turn) is False and turn.group is WRITES
    assert spend_share(turn, spontaneous_share=0.3) == 1.0


@pytest.mark.parametrize("words", [{}, {"mode": "joined_in", "called_mode": "asked"}, {"mode": "asked"},
                                   {"called_mode": "asked"}, {"mode": "", "called_mode": ""},
                                   {"mode": " ", "called_mode": " "}, {"mode": None, "called_mode": None}],
                         ids=["nothing-said", "another-word", "no-word-for-called", "no-mode", "blank",
                              "spaces", "none"])
def test_any_other_turn_writes_nothing_and_stops_at_its_share(words):
    turn = _turn(**words)
    assert is_spontaneous(turn) is True
    assert turn.group == dataclasses.replace(WRITES, write_enabled=False) and WRITES.write_enabled is True
    assert spend_share(turn, spontaneous_share=0.3) == 0.3
    for value in (None, "yes", 1):
        assert _turn(dataclasses.replace(WRITES, write_enabled=value), **words).group.write_enabled is False


def test_nobody_opens_a_turn_to_writes_after_it_is_made():
    turn = _turn()
    for field, value in (("group", WRITES), ("mode", "asked"), ("called_mode", "")):
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(turn, field, value)
    assert turn.group.write_enabled is False


def test_a_called_turn_turned_into_another_loses_the_writes():
    called = _turn(mode="asked", called_mode="asked")
    assert dataclasses.replace(called, mode="joined_in").group.write_enabled is False


def test_a_share_that_is_not_a_fraction_is_nothing_and_so_is_no_turn():
    for share in (0, -1, 1.5, float("nan"), float("inf"), None, "0.5", True, 10 ** 400):
        assert spend_share(_turn(), spontaneous_share=share) == 0.0, share
    assert spend_share(_turn(), spontaneous_share=1) == 1.0
    assert spend_share(None, spontaneous_share=0.5) == 0.0
    assert is_spontaneous(None) is False                                # a turn outside a room


async def test_a_spontaneous_turn_stops_where_a_called_one_still_passes():
    called, own = _turn(mode="asked", called_mode="asked"), _turn(mode="joined_in", called_mode="asked")
    for spent, by_call, by_itself in ((3.0, True, True), (4.0, True, False), (8.0, False, False)):
        for turn, answer in ((called, by_call), (own, by_itself)):
            assert (await _may(spent, share=spend_share(turn, spontaneous_share=0.5)))[0] is answer


def test_what_two_turns_are_equal_by_and_what_the_repr_leaves_out():
    one = _turn(room_lines=("hi there",), author_label="Reader Seven", history=("long ago",), mode="asked")
    assert one == _turn(dataclasses.replace(OPEN, name="Another"), called_mode="asked")
    for field in ("room", "persona_id", "session_prefix"):
        assert one != dataclasses.replace(one, **{field: "another"}), field
    bare = _turn()
    assert (bare.mode, bare.called_mode, bare.author_label, bare.room_lines, bare.history) == (
        "", "", "", (), ())
    assert (one.room_lines, one.author_label, one.history) == (("hi there",), "Reader Seven", ("long ago",))
    shown = repr(dataclasses.replace(one, called_mode="the word"))
    assert "GUIDE" in shown and "asked" in shown and "the word" not in shown
    for private in ("hi there", "Reader Seven", "long ago", ROOM, "a:r:"):
        assert private not in shown


def test_a_spontaneous_session_is_the_rooms_and_the_authors():
    assert engage_session_id("a:r:", "author-1") == "a:r:engage:author-1"
    for prefix, author in (("", "author-1"), ("a:r:", ""), (" ", "x"), ("a:r:", " "), (None, "x"),
                           ("a:r:", None)):
        with pytest.raises(ValueError) as refused:
            engage_session_id(prefix, author)
        assert "author-1" not in str(refused.value)


def test_an_author_said_as_a_number_has_the_session_of_its_text():
    assert engage_session_id("a:r:", 42) == engage_session_id("a:r:", "42") == "a:r:engage:42"
    for nobody in (True, 1.5, b"42"):
        with pytest.raises(ValueError):
            engage_session_id("a:r:", nobody)


async def test_one_lock_per_room_keeps_two_turns_from_passing_the_same_reading():
    assert room_lock_key(_turn()) == "grouproom:a:r:" == room_lock_key(_turn(OPEN, mode="asked"))
    assert room_lock_key(_turn()) != room_lock_key(dataclasses.replace(_turn(), session_prefix="a:q:"))
    locks, spent, ran = {}, [0.0], []

    async def _reader(*, tenant_id, session_prefix):
        await asyncio.sleep(0)
        return spent[0]

    async def _run(turn):
        async with locks.setdefault(room_lock_key(turn), asyncio.Lock()):
            if await room_spend_allows(_reader, OPEN, session_prefix=turn.session_prefix):
                await asyncio.sleep(0)
                spent[0] += 8.0
                ran.append(turn)
    await asyncio.gather(*(_run(_turn()) for _ in range(4)))
    assert len(ran) == 1


def test_the_package_exports_what_it_says():
    for name in doors.__all__:
        assert hasattr(doors, name), name
