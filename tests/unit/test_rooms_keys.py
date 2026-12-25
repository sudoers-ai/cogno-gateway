"""The keys of a room: what they spell, and that no id can be mistaken for two."""

from __future__ import annotations

import itertools
from dataclasses import FrozenInstanceError

import pytest

from cogno_gateway.rooms.keys import (
    PERSON,
    ROOM,
    ROOM_PERSON,
    TENANT,
    KeyFamily,
    RoomKeyError,
    RoomKeys,
)

from tests.unit.rooms_fakes import LIMITS, digits_only, member, room_keys

#: Ids chosen to look like each other once they are joined.
CROOKED = ["a", "a:b", "b", "a%3Ab", "b:c", "%", "*", "a*", "?", "[a]", "a\\", "id", "a:id:b", "A", " a"]


def test_what_each_key_spells():
    keys = room_keys()
    where = ("acme", "Telegram", "-42")
    assert keys.lines(*where) == "room:acme:telegram:-42"
    assert keys.claim(*where, "bot:9") == "room:acme:telegram:-42:id:bot:9"
    assert keys.bot_ids(*where) == "room_botids:acme:telegram:-42"
    assert keys.bot_ids_beside(keys.lines(*where)) == keys.bot_ids(*where)
    assert keys.offtopic(*where, "7") == "room_offtopic:acme:telegram:-42:7"
    assert keys.mute(*where, "7") == "room_mute:acme:telegram:-42:7"
    assert keys.slot("riddle", *where, "7") == "room_riddle:acme:telegram:-42:7"
    assert keys.dm_offtopic("acme", "Telegram", "7") == "dm_offtopic:acme:telegram:7"
    assert keys.dm_mute("acme", "Telegram", "7") == "dm_mute:acme:telegram:7"
    assert keys.family_key("room_brake", *where) == "room_brake:acme:telegram:-42"
    assert keys.family_key("dm_note", "acme", "telegram", "seen", "7") == "dm_note:acme:telegram:seen:7"
    assert keys.family_key("due_index", "acme", "telegram") == "due_index:acme:telegram"


def test_an_id_with_the_separator_or_a_pattern_in_it_is_written_encoded():
    assert room_keys().lines("a:b", "telegram", "*?[%]\\") == "room:a%3Ab:telegram:%2A%3F%5B%25%5D%5C"


@pytest.mark.parametrize("build", ["lines", "bot_ids"])
def test_two_different_rooms_never_share_a_key(build):
    keys = room_keys()
    cells = list(itertools.product(CROOKED, CROOKED, CROOKED))
    written = {getattr(keys, build)(t, c, r) for t, c, r in cells}
    # A channel is a name of the library's, so its case is not an id: «A» and «a» are one channel.
    assert len(written) == len({(t, c.lower(), r) for t, c, r in cells})


def test_two_different_members_never_share_a_key():
    keys = room_keys()
    cells = list(itertools.product(CROOKED, CROOKED, CROOKED))
    for build in (keys.offtopic, keys.mute):
        assert len({build(t, "x", r, p) for t, r, p in cells}) == len(cells)
    assert len({keys.slot("riddle", t, "x", r, p) for t, r, p in cells}) == len(cells)
    assert len({keys.dm_mute(t, "x", p) for t, _r, p in cells}) == len(CROOKED) ** 2


@pytest.mark.parametrize("blank", ["", "   ", None, True, b"a", 1.5, ["a"], int("9" * 4000, 16)],
                         ids=["empty", "spaces", "none", "bool", "bytes", "float", "list", "huge"])
@pytest.mark.parametrize("at", ["tenant", "channel", "room", "person"])
def test_a_missing_id_is_refused_and_its_value_is_not_repeated(at, blank):
    ids = {"tenant": "acme", "channel": "telegram", "room": "r", "person": "p", at: blank}
    with pytest.raises(RoomKeyError) as refusal:
        room_keys().mute(ids["tenant"], ids["channel"], ids["room"], ids["person"])
    assert at in str(refusal.value) and "9999" not in str(refusal.value)


def test_a_numeric_id_is_its_text():
    assert room_keys().lines("acme", "telegram", -42) == "room:acme:telegram:-42"
    assert room_keys().lines("acme", 5, "r") == "room:acme:5:r"


def test_every_other_family_has_to_be_declared():
    with pytest.raises(TypeError):
        RoomKeys(room_prefix="room", private_prefix="dm")
    with pytest.raises(ValueError, match="KeyFamily"):
        RoomKeys(room_prefix="room", private_prefix="dm", families=["room_brake"])
    with pytest.raises(ValueError, match="not declared"):
        room_keys().family_key("somewhere_else", "acme", "telegram", "r")
    with pytest.raises(ValueError, match="not declared"):
        room_keys().slot("puzzle", "acme", "telegram", "r", "p")
    assert RoomKeys(room_prefix="room", private_prefix="dm", families=()).foreign_families == ()


def test_the_table_lists_every_family():
    assert set(room_keys().prefixes()) == {
        "room", "room_botids", "room_offtopic", "room_mute", "room_riddle", "dm_offtopic", "dm_mute",
        "room_brake", "dm_note", "due_index"}


@pytest.mark.parametrize("shape, fits, does_not", [
    (ROOM, ("r",), ()), (ROOM, ("r",), ("r", "p")), (ROOM_PERSON, ("r", "p"), ("r",)),
    (PERSON, ("p",), ()), (TENANT, (), None)])
def test_a_declared_family_is_written_in_its_own_shape(shape, fits, does_not):
    keys = room_keys(families=(KeyFamily("mine", shape),))
    assert keys.family_key("mine", "acme", "telegram", *fits).startswith("mine:acme:telegram")
    if does_not is not None:
        with pytest.raises(ValueError, match="shape"):
            keys.family_key("mine", "acme", "telegram", *does_not)


@pytest.mark.parametrize("prefix", ["", "a b", "a:", ":a", "a*", "a::b", "a[b]", None, "a\n"],
                         ids=lambda p: repr(p))
def test_a_prefix_that_is_not_a_plain_name_is_refused(prefix):
    with pytest.raises(ValueError):
        KeyFamily(prefix, ROOM)
    with pytest.raises(ValueError):
        room_keys(room_prefix=prefix)
    with pytest.raises(ValueError):
        room_keys(private_prefix=prefix)


def test_a_family_is_one_of_the_shapes_and_says_yes_or_no():
    with pytest.raises(ValueError, match="shape"):
        KeyFamily("mine", "anything")
    with pytest.raises(ValueError, match="bool"):
        KeyFamily("mine", PERSON, canonical_person="yes")
    with pytest.raises(ValueError, match="canonical_person function"):
        room_keys(canonical_person=None)
    assert room_keys(families=(), canonical_person=None)
    assert KeyFamily("mine", PERSON, canonical_person=True).canonical_person is True


def test_what_was_checked_cannot_be_changed_afterwards():
    for made, name in ((KeyFamily("mine", ROOM), "prefix"), (room_keys().tenant_scans("acme")[0], "head"),
                       (LIMITS, "lines"), (member("m", "ana"), "text")):
        with pytest.raises(FrozenInstanceError):
            setattr(made, name, "other")


@pytest.mark.parametrize("changed", [
    dict(private_prefix="room"),                              # both are the same family
    dict(families=(KeyFamily("room:acme", ROOM),)),           # inside the lines' space
    dict(families=(KeyFamily("mine", ROOM), KeyFamily("mine", PERSON))),
    dict(room_prefix="due_index:x"),
    dict(slots=("riddle", "riddle"))], ids=["same", "inside", "twice", "outside", "slot"])
def test_two_families_never_share_a_space(changed):
    with pytest.raises(ValueError, match="share"):
        room_keys(**changed)


@pytest.mark.parametrize("slots", [("",), ("mute",), ("offtopic",), ("botids",), ("Riddle",), ("a:b",),
                                   (7,), "abc"], ids=lambda s: repr(s))
def test_a_slot_has_a_plain_name_of_its_own(slots):
    with pytest.raises(ValueError, match="slot"):
        room_keys(slots=slots)


# ── the exact check a purge makes ─────────────────────────────────────────────────────────────────

def _owned(scans, key):
    return any(scan.owns(key) for scan in scans)


def test_a_scan_of_one_tenant_owns_no_key_of_another():
    keys = room_keys()
    for mine, other in itertools.permutations(CROOKED, 2):
        scans = keys.tenant_scans(mine)
        assert _owned(scans, keys.lines(mine, "x", "r")) and _owned(scans, keys.dm_mute(mine, "x", "p"))
        assert not _owned(scans, keys.lines(other, "x", "r"))
        assert not _owned(scans, keys.claim(other, "x", "r", f"{mine}:x"))
        assert not _owned(scans, keys.family_key("due_index", other, "x"))


def test_a_scan_of_one_room_owns_no_key_of_another():
    keys = room_keys()
    for mine, other in itertools.permutations(CROOKED, 2):
        scans = keys.room_scans("acme", mine)
        for build in (keys.lines, keys.bot_ids):
            assert _owned(scans, build("acme", "x", mine)) and not _owned(scans, build("acme", "x", other))
        # Neither a person nor a message whose id is the room's is the room.
        for build in (keys.offtopic, keys.mute):
            assert _owned(scans, build("acme", "x", mine, other))
            assert not _owned(scans, build("acme", "x", other, mine))
        assert not _owned(scans, keys.claim("acme", "x", other, mine))
        assert not _owned(scans, keys.dm_mute("acme", "x", mine))


def test_a_scan_of_one_person_owns_no_key_of_another():
    keys = room_keys(canonical_person=lambda p: p)
    for mine, other in itertools.permutations(CROOKED, 2):
        scans = keys.person_scans("acme", mine)
        assert _owned(scans, keys.mute("acme", "x", other, mine))
        assert not _owned(scans, keys.mute("acme", "x", mine, other))
        assert not _owned(scans, keys.dm_mute("acme", "x", other))
        assert not _owned(scans, keys.lines("acme", "x", mine))


def test_the_claims_are_the_tenants_and_not_the_rooms():
    keys = room_keys()
    claim = keys.claim("acme", "x", "r", "m1")
    assert _owned(keys.tenant_scans("acme"), claim)
    assert not _owned(keys.room_scans("acme", "r"), claim)
    assert not keys.is_lines_key("acme", claim) and keys.is_lines_key("acme", keys.lines("acme", "x", "r"))
    assert not keys.is_lines_key("acme", keys.lines("globex", "x", "r"))


def test_the_canonical_spelling_is_looked_for_only_where_it_is_declared():
    keys = room_keys()
    scans = keys.person_scans("acme", "+7 9")
    assert _owned(scans, keys.family_key("dm_note", "acme", "x", "79"))
    assert _owned(scans, keys.family_key("dm_note", "acme", "x", "+7 9"))
    assert _owned(scans, keys.mute("acme", "x", "r", "+7 9"))
    assert not _owned(scans, keys.mute("acme", "x", "r", "79"))
    # A canonical spelling that comes back blank adds nobody.
    nobody = room_keys(canonical_person=lambda p: "").person_scans("acme", "+7 9")
    assert len(nobody) == len(room_keys(canonical_person=lambda p: p).person_scans("acme", "+7 9"))
    assert digits_only("+7 9") == "79"


def test_a_key_that_does_not_have_its_familys_shape_is_nobodys():
    keys = room_keys()
    person, room = keys.person_scans("acme", "ana"), keys.room_scans("acme", "r")
    for odd in ("room_mute:acme:ana", "room_mute:acme:x:r:more:ana", "dm_mute:acme:ana"):
        assert not _owned(person, odd)
    for odd in ("room:acme:r", "room:acme:x:more:r", "room_mute:acme:r", "room_mute:acme:x:r",
                "room_mute:acme:x:r:ana:more", "room_brake:acme:r"):
        assert not _owned(room, odd)


def test_a_scan_never_shows_an_id_when_it_is_printed():
    shown = repr(room_keys().person_scans("tenant-w", "user-w"))
    assert "user-w" not in shown and "tenant-w" not in shown


# ── ids joined as they come: only by name, and only by the literal True ───────────────────────────

def test_raw_ids_join_everything_as_it_came():
    keys = room_keys(raw_ids=True)
    assert keys.lines("a:b", "X", "") == "room:a:b:x:"
    assert keys.lines("acme", None, "r") == "room:acme::r"
    assert keys.lines("a", "x", "b:r") == keys.lines("a:x", "b", "r")        # why it is not the default
    assert keys.names_nobody("") and not keys.names_nobody("acme")
    assert not room_keys().names_nobody("")


@pytest.mark.parametrize("not_true", [1, "true", "yes", None, 0, ""], ids=lambda v: repr(v))
def test_only_the_literal_true_joins_them_raw(not_true):
    assert room_keys(raw_ids=not_true).lines("a:b", "x", "r") == "room:a%3Ab:x:r"


def test_a_raw_scan_still_reads_its_pattern_literally():
    keys = room_keys(raw_ids=True)
    (lines, *_rest) = keys.tenant_scans("ac*")
    assert lines.pattern == "room:ac\\*:*"
    assert lines.owns("room:ac*:x:r") and not lines.owns("room:acme:x:r")
    room = keys.room_scans("acme", "r")
    assert _owned(room, "room:acme:x:r") and _owned(room, "room_mute:acme:x:r:p")
    assert not _owned(room, "room:acme:x:other:id:r")
    assert not _owned(room, "room_mute:acme:x:other:p")
    assert _owned(keys.person_scans("acme", "p"), "dm_mute:acme:x:p")
    # An id with the separator in it is found as it was written.
    assert _owned(keys.person_scans("acme", "a:b"), "room_mute:acme:x:r:a:b")
    assert _owned(keys.room_scans("acme", "a:b"), "room:acme:x:a:b")
    assert _owned(keys.room_scans("acme", "a:b"), "room_mute:acme:x:a:b:p")
    # What looks like a claim inside a room's id hides the lines from the search, and only the lines.
    assert _owned(keys.room_scans("acme", "a:id:b"), "room_botids:acme:x:a:id:b")
    assert not _owned(keys.room_scans("acme", "a:id:b"), "room:acme:x:a:id:b")
    assert keys.is_lines_key("acme", "room:acme:x:r")
    assert not keys.is_lines_key("acme", "room:acme:x:r:id:1")
