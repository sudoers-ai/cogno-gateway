"""The pause: whether it is on, who can be paused, what «paused?» answers and what is said once."""

from __future__ import annotations

import itertools
import logging
from types import SimpleNamespace

import pytest

from cogno_gateway.rooms.buffer import InMemoryRoomBuffer
from cogno_gateway.rooms.offtopic import (
    MuteState,
    PauseTexts,
    ToggleUnreadable,
    company_toggle,
    counts,
    dm_mute_state,
    is_offtopic,
    mute_state,
    note_and_pause_text,
    note_dm_and_pause_text,
    tenant_in_list,
    toggle_decision,
    toggle_resolve,
)

from tests.unit.rooms_fakes import LIMITS, Clock, room_keys

STAFF = frozenset({"OWNER", "HELPER"})
ON = dict(enabled=True, exempt_roles=STAFF)
TEXTS = PauseTexts(named="{name}, a pause.", unnamed="A pause.")
SAY = dict(ON, limit=LIMITS.offtopic_hits, texts=TEXTS, name_form=lambda label: str(label or "").title())
SECRET = "redis://user:hunter2@cache"


def buffer() -> InMemoryRoomBuffer:
    return InMemoryRoomBuffer(keys=room_keys(), limits=LIMITS, clock=Clock())


@pytest.mark.parametrize("raw, wildcard, on", [
    ("", False, False), (None, False, False), ("  ", False, False), ("1", False, True), (" TRUE ", False, True),
    ("on", False, True), ("yes", False, True), ("no", False, False), ("*", False, False), ("*", True, True),
    ("*", 1, False), ("acme", False, True), ("globex, acme ,", False, True), ("ACME", False, False),
    ("acme2", False, False), ("1,globex", False, False), (",,", False, False), ("globex", True, False),
    ("globex,*", True, False)],
    ids=lambda v: repr(v))
def test_a_tenant_list(raw, wildcard, on):
    assert tenant_in_list("acme", raw, wildcard=wildcard) is on


ORDER = [
    (True, "on", True, True, (False, "off_emergency")),
    (None, "on", True, True, (False, "off_emergency")),
    (0, "on", True, True, (False, "off_emergency")),
    (False, "on", False, False, (True, "room")),
    (False, "off", True, True, (False, "room")),
    (False, "", True, False, (True, "company")),
    (False, "", False, True, (False, "company")),
    (False, "", "true", True, (False, "company")),
    (False, "ON", None, True, (True, "default")),
    (False, "", None, False, (False, "default")),
    (False, "", None, 1, (False, "default"))]


def test_a_lone_star_is_nobody_unless_the_host_says_it_is_everybody():
    assert tenant_in_list("acme", "*") is False and tenant_in_list("*", "x,*") is True
    assert tenant_in_list("None", None) is False


@pytest.mark.parametrize("off, group, company, listed, answer", ORDER)
def test_the_order_of_the_switches(off, group, company, listed, answer):
    given = dict(emergency_off=off, group=group, company=company, in_legacy_list=listed)
    assert toggle_resolve(**given) == answer and toggle_decision(**given) is answer[0]


class Tenants:
    def __init__(self, answer):
        self.answer = answer

    async def get(self, tenant_id):
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


async def test_the_tenants_own_switch():
    async def read(answer, **more):
        return await company_toggle(Tenants(answer), "acme", "pause", **more)

    assert await company_toggle(None, "acme", "pause") is None
    assert await read(None) is None and await read(SimpleNamespace(settings=None)) is None
    assert await read(SimpleNamespace(settings={})) is None
    for value in (True, False):
        assert await read(SimpleNamespace(settings={"pause": value})) is value
    for value in ("false", 0, 1, "on"):
        assert await read(SimpleNamespace(settings={"pause": value})) is None
    for broken in (ConnectionError(SECRET), SimpleNamespace(settings=["pause"])):
        with pytest.raises(ToggleUnreadable) as refusal:
            await read(broken)
        assert "hunter2" not in str(refusal.value) and refusal.value.__context__ is None
        with pytest.raises(ToggleUnreadable):
            await read(broken, unreadable_as_absent=1)
        assert await read(broken, unreadable_as_absent=True) is None


@pytest.mark.parametrize("exempt, refused, shape, judged",
                         list(itertools.product(*[[True, False]] * 3, [True, False, None, 1])))
def test_one_signal_is_enough_and_an_exempt_turn_has_none(exempt, refused, shape, judged):
    assert is_offtopic(exempt=exempt, refused=refused, shape=shape, judged=judged) is (
        not exempt and (refused or shape or judged is True))


@pytest.mark.parametrize("role, enabled, counted", [
    ("GUEST", True, True), ("OWNER", True, False), ("HELPER", True, False), ("owner", True, True),
    ("", True, True), (None, True, True), (["OWNER"], True, True), ("GUEST", False, False),
    ("GUEST", 1, False), ("GUEST", None, False), ("OWNER", False, False)], ids=lambda v: repr(v))
def test_who_can_be_paused(role, enabled, counted):
    assert counts(role, enabled=enabled, exempt_roles=STAFF) is counted


def test_the_exempt_roles_are_a_set():
    with pytest.raises(ValueError, match="set"):
        counts("OWN", enabled=True, exempt_roles="OWNER")


def test_a_state_is_not_a_yes_or_a_no():
    for state in MuteState:
        with pytest.raises(TypeError, match="compare"):
            bool(state)


async def _paused_buffer() -> InMemoryRoomBuffer:
    buf = buffer()
    for _ in range(LIMITS.offtopic_hits):
        await buf.note_offtopic("acme", "telegram", "r1", "ana")
        await buf.note_dm_offtopic("acme", "telegram", "ana")
    return buf


async def _both(buf, person, role, **how):
    """The state in the room and in private, which must agree here."""
    room = await mute_state(buf, "acme", "telegram", "r1", person, role, **how)
    private = await dm_mute_state(buf, "acme", "telegram", person, role, **how)
    assert room is private
    return room


async def test_the_three_answers():
    buf = await _paused_buffer()
    assert await _both(buf, "ana", "GUEST", **ON) is MuteState.MUTED
    assert await _both(buf, "bia", "GUEST", **ON) is MuteState.CLEAR
    assert await mute_state(buf, "acme", "telegram", "r2", "ana", "GUEST", **ON) is MuteState.CLEAR
    assert await _both(buf, "ana", "OWNER", **ON) is MuteState.CLEAR
    assert await _both(buf, "ana", "GUEST", enabled=False, exempt_roles=STAFF) is MuteState.CLEAR
    assert await _both(buf, "", "GUEST", **ON) is MuteState.UNKNOWN


class Fails:
    async def is_muted(self, *where):
        raise ConnectionError(SECRET)

    is_dm_muted = note_offtopic = note_dm_offtopic = is_muted


class Vague:
    async def is_muted(self, *where):
        return "no"

    is_dm_muted = is_muted


async def test_a_buffer_that_does_not_answer_is_not_a_no(caplog):
    for buf in (None, object(), Fails(), Vague()):
        assert await _both(buf, "ana", "GUEST", **ON) is MuteState.UNKNOWN
        assert await _both(buf, "ana", "OWNER", **ON) is MuteState.CLEAR
    # Only the one that failed is a failure: an absent buffer, or one without the method, has no line.
    assert caplog.text.count("event=group_offtopic_store_failed op=is_muted error=ConnectionError") == 1
    assert caplog.text.count("event=group_offtopic_store_failed op=is_dm_muted error=ConnectionError") == 1
    assert len(caplog.records) == 2 and "hunter2" not in caplog.text


async def test_a_person_with_no_id_is_never_looked_up(caplog):
    asked = []

    class Asked:
        async def is_muted(self, *where):
            asked.append(where)

        is_dm_muted = note_offtopic = note_dm_offtopic = is_muted

    assert await _both(Asked(), "", "GUEST", **ON) is MuteState.UNKNOWN
    assert await _note(Asked(), person="") == "" == await _note(Asked(), person="", private=True)
    assert asked == [] == caplog.records


def test_the_two_sentences_of_a_pause():
    with pytest.raises(ValueError):
        PauseTexts(named="A pause.", unnamed="A pause.")
    with pytest.raises(ValueError):
        PauseTexts(named="{name}", unnamed="{name}")
    assert TEXTS.line(" ", lambda label: label) == "A pause."
    assert TEXTS.line("x", lambda label: "{name}") == "{name}, a pause."


async def _note(buf, person="ana", role="GUEST", *, private=False, label="ana", **changed):
    where = ("acme", "telegram") if private else ("acme", "telegram", "r1")
    note = note_dm_and_pause_text if private else note_and_pause_text
    return await note(buf, *where, person, role, **{**SAY, "author_label": label, **changed})


@pytest.mark.parametrize("private", [False, True])
async def test_the_pause_is_announced_once_by_the_turn_that_closes_it(caplog, private):
    caplog.set_level(logging.INFO)
    buf = buffer()
    assert [await _note(buf, private=private) for _ in range(4)] == ["", "", "Ana, a pause.", ""]
    assert caplog.text.count("event=private_author_muted" if private else "event=group_author_muted") == 1
    assert await _note(buf, private=private) == ""
    assert await _note(buf, private=private, label="") == "A pause."
    for _ in range(2):
        await _note(buf, private=private)
    assert await _note(buf, private=private, name_form=lambda label: None) == "A pause."


@pytest.mark.parametrize("private", [False, True])
async def test_nothing_is_counted_for_somebody_who_cannot_be_paused(private):
    buf = buffer()
    for _ in range(LIMITS.offtopic_hits):
        assert await _note(buf, role="OWNER", private=private) == ""
        assert await _note(buf, enabled=False, private=private) == ""
        assert await _note(buf, person="", private=private) == ""
    assert [await _note(buf, private=private) for _ in range(3)] == ["", "", "Ana, a pause."]


@pytest.mark.parametrize("private", [False, True])
async def test_a_count_that_was_not_kept_announces_nothing(caplog, private):
    for buf in (None, object(), Fails()):
        assert await _note(buf, private=private) == ""
    op = "note_dm_offtopic" if private else "note_offtopic"
    (line,) = caplog.records
    assert line.getMessage() == f"event=group_offtopic_store_failed op={op} error=ConnectionError"
    for limit in (0, -1, True, None, 1.5):
        with pytest.raises(ValueError, match="limit"):
            await _note(buffer(), private=private, limit=limit)
