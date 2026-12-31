"""A conversation goes to a person and comes back: one at a time, and nothing said twice."""

import asyncio
import inspect
import logging
from dataclasses import fields
from types import SimpleNamespace

import httpx
import pytest

from cogno_gateway.relay import handoff as H
from cogno_gateway.relay.delivery import DeliveryState
from cogno_gateway.relay.handoff import (ACTIVE, AGENT_IN, CLIENT_IN, HandoffRoles, HandoffTimes, HumanRelay,
                                         InMemoryHandoffStore, QUEUED, RelayCommands, RelayOptions,
                                         START_REFUSALS, SYSTEM_REMINDER, UNREACHABLE, chosen_id,
                                         contact_handle, render_recent)
from cogno_gateway.relay.wording import TEXT_FIELDS, Wording, english_texts
from cogno_gateway.types import SendResult

S = DeliveryState
SECRET = "the secret words"
REFUSED, LOST = httpx.ConnectError(SECRET), httpx.ReadTimeout(SECRET)
ROLES = HandoffRoles(contacts=frozenset({"CLIENT"}), staff=frozenset({"SELLER", "OWNER"}))
REASONS = frozenset({"asked", "gave_up"})
TIMES = HandoffTimes(reminder_default=4, reminder_max=30, idle_default=15, idle_min=3, idle_max=90)


def short(key, lang="en", **fields):
    """Every sentence as its key and its fields, so a test reads what was said and to whom."""
    if lang not in ("en", "eo"):
        raise KeyError(lang)
    return "|".join([key if lang == "en" else f"{lang}:{key}", *(str(v) for v in fields.values())])


class Meeting(InMemoryHandoffStore):
    """The store of one process, where two callers meet between a reading and what they do with it."""

    async def queued_for_agent(self, tenant_id, agent_id):
        found = await super().queued_for_agent(tenant_id, agent_id)
        await asyncio.sleep(0)
        return found

    async def messages(self, tenant_id, handoff_id):
        found = await super().messages(tenant_id, handoff_id)
        await asyncio.sleep(0)
        return found

    async def stale(self, **clocks):
        found = await super().stale(**clocks)
        await asyncio.sleep(0)
        return found


class Rig:
    def __init__(self, *, options=RelayOptions(), commands=RelayCommands(), store=None, reasons=REASONS, **more):
        self.now, self.sent, self.answers = 1000.0, [], {}
        self.store = store or Meeting(clock=lambda: self.now)
        self.relay_of = HumanRelay(self.store, wording=Wording(short, "en", {"en": "Bot", "eo": "Roboto"}),
                                   roles=ROLES, times=TIMES, commands=commands, options=options, reasons=reasons,
                                   digest=lambda v: "sha", clock=lambda: self.now, **more)

    async def send(self, to, text):
        await asyncio.sleep(0)
        answer = self.answers.get(to, S.SENT)
        answer = answer.get(text.split("|")[0], S.SENT) if isinstance(answer, dict) else answer
        if isinstance(answer, Exception):
            raise answer
        self.sent.append((to, text))
        return answer

    def said(self):
        found, self.sent = self.sent, []
        return found

    async def start(self, client="cli", agent="Sable", **more):
        given = dict(tenant_id="acme", client_id=client, agent_id=agent, client_label=client.title(),
                     client_role="CLIENT", enabled=True, reason="asked", send=self.send)
        return await self.relay_of.start(**{**given, **more})

    async def write(self, sender, text, **more):
        given = dict(tenant_id="acme", sender_id=sender, text=text, send=self.send, received_at=self.now + 0.5)
        outcome = await self.relay_of.relay(**{**given, **more})
        assert bool(outcome) is outcome.handled is (outcome.kind != "none")      # carried here: no turn runs
        return outcome

    async def expire(self, **more):
        given = dict(queue_ttl_s=600, idle_ttl_s=300, send_for=self.send_for)
        return await self.relay_of.expire(**{**given, **more})

    async def remind(self, **more):
        return await self.relay_of.remind(**{**dict(send_for=self.send_for), **more})

    async def send_for(self, tenant_id):
        return self.send

    def statuses(self):
        return [h.status for h in self.store._by_id.values()]


def answering(value):
    async def _answer(*args, **more):
        if isinstance(value, Exception):
            raise value
        return value
    return _answer


class Threaded:
    """A sender that is also told in which session the contact wrote."""

    def __init__(self, rig):
        self.rig, self.told = rig, []

    async def __call__(self, to, text):
        return await self.on_thread(to, text, None)

    async def on_thread(self, to, text, session_id):
        self.told.append((to, text.split("|")[0], session_id))
        return await self.rig.send(to, text)


# ── who may be handed to a person ────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("role", ["SELLER", "owner", "visitor", "", None, "CLIENT;DROP"])
async def test_only_a_listed_contact_is_handed_to_a_person(role, caplog):
    rig = Rig()
    with caplog.at_level(logging.INFO):
        outcome = await rig.start(client_role=role)
    assert (bool(outcome), outcome.refused, rig.sent, rig.statuses()) == (False, "role", [], [])
    known = str(role or "").upper()
    token = "refused_role:" + (known if known in ("SELLER", "OWNER") else "UNKNOWN")
    assert f"event=relay_role_refused token={token} reason=asked" in caplog.text
    assert "DROP" not in caplog.text


async def test_the_reason_in_a_line_is_one_the_host_wrote_in_its_code(caplog):
    """One plain word is also what a person's name looks like."""
    with caplog.at_level(logging.INFO):
        for reason in ("Quill", "quill", "asked", " GAVE_UP ", "", None, "quill called"):
            await Rig().start(client_role="SELLER", reason=reason)
        closed = Rig(reasons=frozenset())
        await closed.start(client_role="SELLER", reason="asked")
    said = [r.getMessage().split("reason=")[1].split()[0] for r in caplog.records]
    assert said == ["other", "other", "asked", "gave_up", "-", "-", "other", "other"]
    for bad in (frozenset({"Quill Umber"}), frozenset({"a b"}), frozenset({""}), {"asked"}, ["asked"], None):
        with pytest.raises(ValueError):
            Rig(reasons=bad)


def test_an_unknown_role_is_a_contact_only_by_the_literal_option():
    loose = HandoffRoles(ROLES.contacts, ROLES.staff, unknown_is_contact=True)
    assert [loose.may_hand_off(r) for r in ("client ", "x", None, "SELLER")] == [True, True, True, False]
    assert HandoffRoles(ROLES.contacts, ROLES.staff, unknown_is_contact=1).may_hand_off("x") is False
    for bad in ((frozenset(), frozenset({"A"})), (frozenset({"A"}), frozenset({"A"}))):
        with pytest.raises(ValueError):
            HandoffRoles(*bad)


@pytest.mark.parametrize("more, refused", [
    (dict(enabled=False), "disabled"), (dict(enabled=1), "disabled"), (dict(enabled=None), "disabled"),
    (dict(agent=""), "nobody_to_attend"), (dict(agent="  "), "nobody_to_attend"),
    (dict(agent=None), "nobody_to_attend"), (dict(client=""), "nobody_to_attend"),
    (dict(client="same", agent="same"), "nobody_to_attend"), (dict(tenant_id=""), "nobody_to_attend"),
    (dict(tenant_id=None), "nobody_to_attend")], ids=str)
async def test_what_opens_nothing(more, refused):
    rig = Rig()
    outcome = await rig.start(**more)
    assert (outcome.refused, rig.sent, rig.statuses()) == (refused, [], [])
    assert refused in START_REFUSALS


# ── to begin ─────────────────────────────────────────────────────────────────────────────────────
async def test_the_attendant_hears_first_and_then_the_contact():
    rig = Rig()
    outcome = await rig.start(recent="Cli: hello", session_id="s-1")
    assert outcome and (outcome.agent, outcome.client) == (S.SENT, S.SENT)
    assert rig.said() == [("Sable", "opening|Cli"), ("Sable", "recent_header|Cli: hello"),
                          ("cli", "opening_client")]
    row = outcome.handoff
    assert (row.status, row.session_id, row.trigger_reason) == (ACTIVE, "s-1", "asked")
    assert not any(w in repr(row) for w in ("cli", "Cli", "Sable", "s-1", "asked"))
    assert (await rig.start()).refused == "already_open" and rig.said() == []


async def test_a_second_contact_waits_and_is_told_so():
    rig = Rig()
    await rig.start()
    rig.said()
    outcome = await rig.start("two", recent="r")
    assert outcome.handoff.status == QUEUED
    assert rig.said() == [("Sable", "queued_agent|Two|1"), ("Sable", "recent_header|r"),
                          ("two", "queued_client")]
    assert (await rig.start("two")).refused == "already_open"
    assert (await rig.start("two", tenant_id="other")).handoff.status == ACTIVE      # another company's


async def test_nobody_is_on_both_sides(caplog):
    """The attendant of one contact asks for a person too: what they write would have two places to go."""
    rig = Rig()
    await rig.start()
    await rig.start("two")
    rig.said()
    for busy in ("Sable", "cli", "two"):
        given = dict(client="Sable", agent="Umber") if busy == "Sable" else dict(client="new", agent=busy)
        outcome = await rig.start(**given)
        assert (bool(outcome), outcome.refused, rig.said()) == (False, "both_sides", [])
    assert (await rig.start("two", agent="cli")).refused == "already_open"
    assert "both_sides" in START_REFUSALS and rig.statuses() == [ACTIVE, QUEUED]
    assert (await rig.start("Sable", agent="cli", tenant_id="other")).handoff.status == ACTIVE
    rig = Rig()                                                       # the attendant of a line, with nobody yet
    row = (await rig.start()).handoff
    await rig.start("two")
    await rig.store.finish("acme", row.id)
    assert (await rig.start("Sable", agent="Umber")).refused == "both_sides"
    await rig.store.finish("acme", (await rig.store.queued_by_client("acme", "two")).id)
    assert await rig.start("Sable", agent="Umber")                    # and free again when it is over
    assert await rig.write("Sable", "I need a hand") and rig.said()[-1][0] == "Umber"


async def test_contacts_that_arrive_together_are_never_both_opened():
    rig = Rig()
    outcomes = await asyncio.gather(*(rig.start(c) for c in ("one", "two", "three")))
    assert sorted(o.handoff.status for o in outcomes) == [ACTIVE, QUEUED, QUEUED]
    rig = Rig()
    outcomes = await asyncio.gather(*(rig.start() for _ in range(3)))
    assert sorted(bool(o) for o in outcomes) == [False, False, True]
    assert [t for to, t in rig.said() if to == "cli"] == ["opening_client"]


async def test_an_attendant_nobody_could_reach_opens_nothing():
    for busy in (False, True):
        rig = Rig()
        if busy:
            await rig.start("first")
        rig.said()
        rig.answers["Sable"] = REFUSED
        outcome = await rig.start(recent="r")
        assert (bool(outcome), outcome.refused, rig.said()) == (False, "agent_unreachable", [])
        assert rig.statuses()[-1] == UNREACHABLE
        assert not await rig.relay_of.in_handoff("acme", "cli")
        assert not await rig.write("cli", "hello")                     # the agent answers them again


@pytest.mark.parametrize("fails", [False, True])
async def test_a_contact_called_while_the_line_is_being_announced(fails):
    rig = Rig()
    row = (await rig.start()).handoff

    async def slow(to, text):
        if text.startswith("queued_agent|"):
            await rig.relay_of.finish(row, send=rig.send)
            if fails:
                raise REFUSED
        return await rig.send(to, text)
    rig.said()
    outcome = await rig.start("two", send=slow, recent="r")
    assert outcome and (outcome.agent, outcome.client) == (S.NOT_SENT if fails else S.SENT, S.UNKNOWN)
    assert [t for to, t in rig.said() if to == "two"] == ["promoted_client"]          # and not "in line" after it
    assert (await rig.store.active_by_client("acme", "two")) and rig.statuses() == [H.FINISHED, ACTIVE]


async def test_a_contact_who_asks_again_while_the_line_is_being_announced_hears_of_the_new_place_only():
    rig = Rig()
    await rig.start()
    asked = []

    async def slow(to, text):
        if text.startswith("queued_agent|") and not asked:
            asked.append(await rig.store.queued_by_client("acme", "two"))
            await rig.store.finish("acme", asked[0].id, status=H.EXPIRED)
            assert (await rig.start("two")).client is S.SENT
        return await rig.send(to, text)
    rig.said()
    assert (await rig.start("two", send=slow)).client is S.UNKNOWN
    assert [t for to, t in rig.said() if to == "two"] == ["queued_client"]


async def test_a_conversation_that_ended_while_its_notice_failed_promises_nothing():
    rig = Rig()

    async def slow(to, text):
        await rig.store.finish("acme", (await rig.store.active_by_client("acme", "cli")).id)
        raise REFUSED
    outcome = await rig.start(send=slow, recent="r")
    assert (outcome.refused, rig.said(), rig.statuses()) == ("agent_unreachable", [], [H.FINISHED])


async def test_a_doubt_about_the_attendant_keeps_the_handoff():
    rig = Rig()
    rig.answers["Sable"] = LOST
    outcome = await rig.start()
    assert outcome and (outcome.agent, outcome.client) == (S.UNKNOWN, S.SENT)
    rig.answers = {"Sable": {"recent_header": REFUSED}}
    assert await rig.start("two", agent="Umber", recent="r")


# ── while it lasts ───────────────────────────────────────────────────────────────────────────────
async def test_who_is_in_a_handoff():
    rig = Rig()
    await rig.start()
    await rig.start("two")
    for person, there in (("cli", True), ("Sable", True), ("two", True), ("other", False), ("", False),
                          (None, False)):
        assert await rig.relay_of.in_handoff("acme", person) is there
    assert await rig.relay_of.in_handoff("other", "cli") is False
    assert await rig.relay_of.in_handoff("", "cli") is False
    for person in ("other", "", "  ", None):
        outcome = await rig.write(person, "hi")
        assert (bool(outcome), outcome.kind) == (False, "none")
    assert not await rig.write("cli", "hi", tenant_id="other") and not await rig.write("cli", "hi", tenant_id="")


async def test_each_side_hears_the_other():
    rig = Rig()
    row = (await rig.start()).handoff
    rig.said()
    outcome = await rig.write("cli", "hello\nthere")
    assert (outcome.kind, outcome.delivery) == ("client", S.SENT)
    outcome = await rig.write("Sable", "good morning")
    assert (outcome.kind, outcome.delivery) == ("agent", S.SENT)
    rig.now += 8
    await rig.write("Sable", "how can I help")
    assert (await rig.store.active_by_id("acme", row.id)).last_activity_at == 1008.0
    assert rig.said() == [("Sable", "client_line|Cli|hello\nthere"), ("cli", "good morning"),
                          ("Sable", "first_relayed|Cli"), ("cli", "how can I help")]
    assert await rig.store.messages("acme", row.id) == [
        (CLIENT_IN, "hello\nthere"), (AGENT_IN, "good morning"), (AGENT_IN, "how can I help")]


async def test_the_words_of_the_attendant_are_only_theirs():
    rig = Rig()
    await rig.start()
    rig.said()
    assert (await rig.write("cli", "finish")).kind == "client"
    assert rig.said() == [("Sable", "client_line|Cli|finish")] and rig.statuses() == [ACTIVE]
    for text in ("finish", "/history", "/oops"):
        assert not await rig.write("somebody else", text)
    assert rig.said() == []


async def test_a_blank_company_is_nobodys_even_when_a_row_says_so():
    rig = Rig()
    rig.store._by_id["h"] = H.Handoff(id="h", tenant_id="", client_id="cli", agent_id="Sable")
    assert await rig.relay_of.in_handoff("", "cli") is False
    assert not await rig.write("cli", "x", tenant_id="") and rig.sent == []


@pytest.mark.parametrize("bad", [5550100, 5550100.0, b"cli", ("cli",), 0])
async def test_an_id_that_is_no_text_is_refused_and_never_read_as_somebody_with_nobody(bad):
    """It matches no row, and the host would run a turn over the person who attends them."""
    rig = Rig()
    await rig.start(str(bad))
    rig.said()
    for ids in (dict(sender_id=bad), dict(sender_id="cli", tenant_id=bad)):
        given = {**dict(tenant_id="acme"), **ids}
        with pytest.raises(ValueError, match="^an id is text$"):
            await rig.relay_of.relay(text="hi", received_at=rig.now, send=rig.send, **given)
        with pytest.raises(ValueError, match="^an id is text$"):
            await rig.relay_of.in_handoff(**given)
    assert rig.said() == []
    assert (await rig.write(str(bad), "hi")).kind == "client"             # the same id, as text
    for nobody in (None, "", " "):
        assert not await rig.write(nobody, "hi") and not await rig.relay_of.in_handoff("acme", nobody)


async def test_the_attendant_is_told_sent_only_about_what_was():
    for answer, told in ((S.UNKNOWN, False), (None, False), (S.SENT, True)):
        rig = Rig()
        await rig.start()
        rig.said()
        rig.answers["cli"] = answer
        assert (await rig.write("Sable", "hi")).delivery is (answer or S.UNKNOWN)
        assert (("Sable", "first_relayed|Cli") in rig.said()) is told
    rig = Rig(options=RelayOptions(confirm_in_doubt=True))
    await rig.start()
    rig.answers["cli"] = None
    await rig.write("Sable", "hi")
    assert rig.said()[-1] == ("Sable", "first_relayed|Cli")


async def test_a_message_that_did_not_go_can_be_written_again_and_one_in_doubt_cannot():
    rig = Rig()
    row = (await rig.start()).handoff
    rig.said()
    rig.answers["cli"] = REFUSED
    rig.now += 50
    outcome = await rig.write("Sable", "hi")
    assert (bool(outcome), outcome.kind, outcome.delivery) == (True, "agent", S.NOT_SENT)
    assert await rig.store.messages("acme", row.id) == []
    assert (await rig.store.active_by_id("acme", row.id)).last_activity_at == 1000.0
    rig.answers["cli"] = LOST
    assert (await rig.write("Sable", "hi")).delivery is S.UNKNOWN
    rig.answers = {}
    assert (await rig.write("Sable", " HI ")).kind == "repeat"          # it may be there already
    assert rig.said() == []
    assert (await rig.write("Sable", "hi again")).delivery is S.SENT


async def test_an_automatic_reply_of_the_attendant_keeps_nothing_alive():
    rig = Rig()
    row = (await rig.start()).handoff
    await rig.write("Sable", "I am out of the office")
    rig.said()
    rig.now += 60
    assert (await rig.write("Sable", "I am  out of the óffice")).kind == "repeat"
    assert rig.said() == [] and (await rig.store.active_by_id("acme", row.id)).last_activity_at == 1000.0


async def test_a_line_that_did_not_reach_the_attendant_is_kept_and_said():
    rig = Rig()
    row = (await rig.start()).handoff
    rig.answers["Sable"] = REFUSED
    rig.now += 9
    assert (await rig.write("cli", "hello")).delivery is S.NOT_SENT
    assert await rig.store.messages("acme", row.id) == [(CLIENT_IN, "hello")]
    assert (await rig.store.active_by_id("acme", row.id)).last_activity_at == 1000.0
    rig.answers["Sable"] = LOST
    assert (await rig.write("cli", "hello")).delivery is S.UNKNOWN
    assert (await rig.store.active_by_id("acme", row.id)).last_activity_at == 1009.0


async def test_a_contact_in_line_is_heard_when_their_turn_comes():
    rig = Rig()
    await rig.start()
    await rig.start("two")
    rig.said()
    assert (await rig.write("two", "a")).kind == "queued"
    await rig.write("two", "b")
    assert rig.said() == []
    assert (await rig.write("Sable", "FINISH.")).kind == "finished"
    assert rig.said() == [("Sable", "finished_agent|Cli"), ("cli", "finished_client|Bot"),
                          ("Sable", "promoted|Two"), ("Sable", "client_line|Two|a"),
                          ("Sable", "client_line|Two|b"), ("two", "promoted_client")]
    assert (await rig.write("Sable", "hi")).kind == "agent" and rig.said()[0] == ("two", "hi")


async def two_called(rig, *answers):
    """The second contact wrote a, b and c in line, and is called. The channel gives ``answers`` to b."""
    row = (await rig.start()).handoff
    waiting = (await rig.start("two")).handoff
    for text in "abc":
        await rig.write("two", text)
    rig.said()
    answers, tried = list(answers), []

    async def send(to, text):
        if text == "client_line|Two|b":
            tried.append(text)
            answer = answers.pop(0) if answers else S.SENT
            if callable(answer):
                answer = await answer(waiting)
            if isinstance(answer, Exception):
                raise answer
            if answer is not S.SENT:
                return answer
        return await rig.send(to, text)
    try:
        await rig.relay_of.finish(row, send=send)
    finally:
        rig.waiting = waiting
    return [t for _, t in rig.said()[2:]], len(tried)


LINES = [f"client_line|Two|{x}" for x in "abc"]


@pytest.mark.parametrize("answer, tries, kept, error", [
    (REFUSED, 1, 0, ""), (REFUSED, 2, 1, "ConnectError"), (SendResult(ok=False, error="502 bad gateway"), 2, 1, "none"),
    (LOST, 1, 0, ""), (None, 1, 0, "")], ids=["once", "twice", "twice, answered", "in doubt", "no answer"])
async def test_a_line_the_channel_refused_is_tried_once_more_and_then_kept(answer, tries, kept, error, caplog):
    rig = Rig()
    said, tried = await two_called(rig, *[answer] * tries)
    went = answer is REFUSED and not kept
    assert said == ["promoted|Two", *(LINES if went else [LINES[0], LINES[2]]), "promoted_client"]
    assert tried == (2 if answer is not None and answer is not LOST else 1)         # a doubt is not repeated
    assert [m for _, m in await rig.store.messages("acme", rig.waiting.id)] == ["a", "b", "c"]
    line = f"event=relay_lines_not_carried tenant_sha=sha kept=1 of=3 error={error}"
    assert (line in caplog.text) is bool(kept) is ("relay_lines_not_carried" in caplog.text)
    assert SECRET not in caplog.text and "client_line" not in caplog.text


async def test_the_lines_of_a_conversation_that_ended_are_not_sent_after_it(caplog):
    rig = Rig()

    async def ends(waiting):
        await rig.relay_of.finish(waiting, send=rig.send)
        return S.SENT
    said, _ = await two_called(rig, ends)
    assert said[:5] == ["promoted|Two", LINES[0], "finished_agent|Two", "finished_client|Bot", LINES[1]]
    assert LINES[2] not in said and "kept=1 of=3 error=none" in caplog.text


async def test_the_option_lets_the_error_of_a_line_out_and_what_was_left_is_counted(caplog):
    for answers, raised in (((REFUSED,), None), ((REFUSED, REFUSED), httpx.ConnectError), ((LOST,), httpx.ReadTimeout)):
        rig = Rig(options=RelayOptions(raise_errors=True))
        caplog.clear()
        if raised is None:
            assert (await two_called(rig, *answers))[1] == 2 and "not_carried" not in caplog.text
            continue
        with pytest.raises(raised):
            await two_called(rig, *answers)
        assert "kept=2 of=3" in caplog.text and rig.said()[-1] == ("Sable", LINES[0])


async def test_a_contact_whose_conversation_ended_is_not_told_it_is_their_turn():
    """The attendant ended it while the lines were on their way, or right after the notice."""
    rig = Rig()

    async def ends(waiting):
        await rig.relay_of.finish(waiting, send=rig.send)
        return S.SENT
    said, _ = await two_called(rig, S.SENT)
    assert said[-1] == "promoted_client"
    rig = Rig()
    said, _ = await two_called(rig, ends)
    assert "finished_client|Bot" in said and "promoted_client" not in said
    rig = Rig()

    async def quick(to, text):
        if text.startswith("recent_header"):
            assert (await rig.write("Sable", "finish")).kind == "finished"
        return await rig.send(to, text)
    outcome = await rig.start(send=quick, recent="r")
    assert (outcome.agent, outcome.client) == (S.SENT, S.UNKNOWN)
    assert [t for to, t in rig.said() if to == "cli"] == ["finished_client|Bot"]


@pytest.mark.parametrize("arrives", [True, False])
async def test_a_conversation_that_ends_while_its_notice_is_on_its_way(arrives):
    """Ended from a panel, more than a minute after the notice left. The notice is read after the goodbye, so what
    is over is said last; and the contact hears one goodbye, whether the notice went or not."""
    rig = Rig()
    row = (await rig.start()).handoff
    waiting = (await rig.start("two")).handoff
    await rig.write("two", "a")
    rig.said()

    async def slow(to, text):
        if text.startswith("promoted|"):
            rig.now += 60
            assert await rig.relay_of.finish(waiting, send=rig.send)
            if not arrives:
                raise REFUSED
        return await rig.send(to, text)
    await rig.relay_of.finish(row, send=slow)
    said = rig.said()[2:]
    assert [t for to, t in said if to == "two"] == ["finished_client|Bot"]
    assert [t for to, t in said if to == "Sable"] == (
        ["finished_agent|Two", "promoted|Two", "finished_agent|Two"] if arrives else ["finished_agent|Two"])


@pytest.mark.parametrize("in_line", [False, True], ids=["opened", "called from the line"])
@pytest.mark.parametrize("first, second", [("moss", "fenn"), ("fenn", "moss")])
async def test_what_is_written_to_one_contact_never_reaches_the_next_when_a_panel_ends_the_first(first, second, in_line):
    """The panel acts while the notice of the first conversation is on its way, and another contact asks for a
    person before it arrives. The attendant reads the first name last, and answers that one."""
    rig, ends = Rig(), []

    async def meanwhile():
        row = await rig.store.active_by_client("acme", first)
        ends.append(bool(await rig.relay_of.finish(row, send=rig.send)))
        rig.now += 1
        await rig.start(second)
        rig.now += 1

    async def slow(to, text):
        if text.split("|")[0] in ("opening", "promoted") and not ends:
            await meanwhile()
        return await rig.send(to, text)
    if in_line:
        before = (await rig.start("before")).handoff
        await rig.start(first)
        await rig.relay_of.finish(before, send=slow)
    else:
        await rig.start(first, send=slow)
    rig.now += 1
    notices = [t for to, t in rig.said() if to == "Sable" and t.split("|")[0] in ("opening", "promoted")]
    assert notices[-1].split("|")[1] == first.title()
    outcome = await rig.write("Sable", "only for the first")
    assert [to for to, t in rig.said() if t == "only for the first"] == [first] and outcome.delivery is S.SENT
    assert ends == [False]                                                # and once it was read, it can be ended
    outcome = await rig.relay_of.finish(await rig.store.active_by_client("acme", first), send=rig.send)
    assert outcome and outcome.promoted.client_id == second


async def test_a_conversation_is_ended_from_outside_when_nobody_is_telling_the_attendant():
    """In doubt, a minute after the last notice; read before it was announced, at once; in line, at once."""
    rig, kept = Rig(), []

    async def keep(ended):
        kept.append(ended.client_id)
    rig.answers["Sable"] = LOST
    row = (await rig.start()).handoff
    waiting = (await rig.start("two")).handoff
    rig.said()
    rig.now += 59
    outcome = await rig.relay_of.finish(row, send=rig.send, on_finish=keep)
    assert (bool(outcome), outcome.promoted, rig.said(), kept) == (False, None, [], [])
    assert rig.statuses() == [ACTIVE, QUEUED]
    assert await rig.relay_of.finish(waiting, send=rig.send, on_finish=keep)
    assert rig.statuses() == [ACTIVE, H.FINISHED]
    rig.now += 1
    assert await rig.relay_of.finish(row, send=rig.send, on_finish=keep)
    assert kept == ["two", "cli"] and rig.statuses() == [H.FINISHED, H.FINISHED]
    assert not await rig.relay_of.finish(row, send=rig.send, on_finish=keep) and len(kept) == 2
    rig.answers = {}
    known = await rig.store.open("acme", "cli", "Sable", client_label="Cli")
    assert await rig.store.mark_announced("acme", known.id, at=rig.now) == []
    assert known.announced_at is None and await rig.relay_of.finish(known, send=rig.send)
    called = await rig.store.open("acme", "cli", "Sable", client_label="Cli")
    was_in_line = H.replace(called, status=QUEUED)                        # called since the panel read it
    assert not await rig.relay_of.finish(was_in_line, send=rig.send) and rig.statuses()[-1] == ACTIVE


async def test_what_was_written_in_line_stays_in_the_store_whoever_ends_it(caplog):
    """The words of a contact nobody read are the host's to deliver: no ending of a sweep calls a hook of the host,
    and the log counts only the lines of a conversation that had begun."""
    rig = Rig()
    rig.answers["Rue"] = None                                             # nobody knows whether Rue was told
    await rig.start()
    rows = [(await rig.start("two")).handoff, (await rig.start("three", agent="Rue")).handoff]
    for contact in ("two", "three"):
        assert (await rig.write(contact, f"{contact} waits")).kind == "queued"
    rig.now += 601
    assert (await rig.expire(idle_ttl_s=None)).changed == 2
    assert rig.statuses() == [ACTIVE, H.EXPIRED, UNREACHABLE]
    assert [await rig.store.messages("acme", r.id) for r in rows] == [
        [(CLIENT_IN, "two waits")], [(CLIENT_IN, "three waits")]]
    assert "relay_lines_not_carried" not in caplog.text and "waits" not in "".join(t for _, t in rig.sent)
    rig.now += 10 ** 8                                                    # years: a closed row stays as it was
    await rig.expire()
    assert await rig.store.messages("acme", rows[0].id) == [(CLIENT_IN, "two waits")]
    assert not {"on_finish"} & set(inspect.signature(HumanRelay.expire).parameters)


async def test_a_notice_somebody_else_got_through_is_followed_up_once():
    """The first caller was slow, and the notice was said again meanwhile."""
    rig = Rig()

    async def slow(to, text):
        if text.startswith("opening|"):
            rig.now += 60
            assert (await rig.expire(idle_ttl_s=None)).called == 1
        return await rig.send(to, text)
    outcome = await rig.start(send=slow)
    assert outcome.client is S.UNKNOWN
    assert rig.said() == [("Sable", "promoted|Cli"), ("cli", "promoted_client"), ("Sable", "opening|Cli")]


async def called_while_writing(rig, moment):
    """A contact in line writes, and is called right after ``moment``, one of the calls of the store."""
    row = (await rig.start()).handoff
    await rig.start("two")
    rig.said()
    real = getattr(rig.store, moment)

    async def then_called(*args, **more):
        if moment == "record_message":
            setattr(rig.store, moment, real)
            await rig.relay_of.finish(row, send=rig.send)
            return await real(*args, **more)
        found = await real(*args, **more)
        setattr(rig.store, moment, real)
        await rig.relay_of.finish(row, send=rig.send)
        return found
    setattr(rig.store, moment, then_called)


@pytest.mark.parametrize("moment", ["active_by_client", "queued_by_client", "record_message"])
async def test_a_contact_called_while_they_write_is_heard_once(moment):
    rig = Rig()
    await called_while_writing(rig, moment)
    outcome = await rig.write("two", "are you there?")
    assert outcome.handled and outcome.kind == ("queued" if moment == "active_by_client" else "client")
    if moment == "active_by_client":                       # only the readings of the line come before it
        await rig.relay_of.finish((await rig.store.active_by_client("acme", "cli")), send=rig.send)
    heard = [text for to, text in rig.said() if text.endswith("are you there?")]
    assert heard == ["client_line|Two|are you there?"]


async def test_a_contact_who_writes_during_the_notice_is_not_repeated():
    rig = Rig()
    row = (await rig.start()).handoff
    await rig.start("two")
    await rig.write("two", "a")
    rig.said()

    async def slow(to, text):
        if text.startswith("promoted|"):
            assert (await rig.write("two", "b")).kind == "queued"             # kept: nobody knows of them yet
        return await rig.send(to, text)
    await rig.relay_of.finish(row, send=slow)
    assert [t for to, t in rig.said() if "client_line" in t] == ["client_line|Two|a", "client_line|Two|b"]


async def test_what_a_contact_writes_while_their_attendant_is_being_told_comes_after_the_notice():
    rig = Rig()

    async def slow(to, text):
        if text.startswith("opening|"):
            assert (await rig.write("cli", "are you there?")).kind == "queued"
        return await rig.send(to, text)
    await rig.start(send=slow, recent="r")
    assert rig.said() == [("Sable", "opening|Cli"), ("Sable", "recent_header|r"),
                          ("Sable", "client_line|Cli|are you there?"), ("cli", "opening_client")]


async def test_a_contact_who_is_being_called_is_in_a_handoff():
    for moment in ("queued_by_client", "active_by_client"):
        rig = Rig()
        await called_while_writing(rig, moment)
        assert await rig.relay_of.in_handoff("acme", "two") is True


async def test_a_contact_who_never_stands_still_is_told_it_did_not_go():
    rig = Rig()
    await rig.start()
    await rig.start("two")
    rig.said()
    rig.store.record_message = answering(False)
    outcome = await asyncio.wait_for(rig.write("two", "x"), 5)
    assert (outcome.kind, outcome.delivery, rig.said()) == ("client", S.NOT_SENT, [])


async def test_a_row_that_bridges_somebody_to_themselves_is_closed():
    for status in (ACTIVE, QUEUED):
        rig = Rig()
        row = H.Handoff(id="h", tenant_id="acme", client_id="cli", agent_id="cli", status=status)
        rig.store._by_id["h"] = row
        assert not await rig.write("cli", "hello")
        assert rig.statuses() == [H.FINISHED] and rig.sent == []


# ── when it was written ──────────────────────────────────────────────────────────────────────────
async def test_what_was_written_before_the_notice_never_reaches_the_next_contact(caplog):
    """The attendant records a clip for one contact and ends the conversation while its text is being made."""
    rig = Rig()
    await rig.start()
    await rig.start("two")
    rig.now += 10
    recorded = rig.now
    rig.now += 2
    assert (await rig.write("Sable", "finish")).kind == "finished"            # and the next one is called
    rig.said()
    rig.now += 3
    with caplog.at_level(logging.INFO):
        outcome = await rig.write("Sable", "your price is ninety", received_at=recorded)
    assert (outcome.kind, outcome.delivery, rig.said()) == ("late", S.NOT_SENT, [])
    row = await rig.store.active_by_client("acme", "two")
    assert await rig.store.messages("acme", row.id) == [] and row.announced_at == 1012.0
    assert "event=relay_late_refused tenant_sha=sha" in caplog.text and "ninety" not in caplog.text
    assert (await rig.write("Sable", "good morning")).delivery is S.SENT
    assert rig.said()[0] == ("two", "good morning")


@pytest.mark.parametrize("text", ["finish", "/history", "/oops", "hello"])
async def test_a_command_of_before_the_notice_is_not_for_this_conversation(text):
    rig = Rig()
    await rig.start()
    rig.said()
    for early in (999.0, 1000.0):                                           # before it, or as it went
        outcome = await rig.write("Sable", text, received_at=early)
        assert (outcome.kind, rig.said(), rig.statuses()) == ("late", [], [ACTIVE])
    assert (await rig.write("Sable", text, received_at=1000.1)).kind != "late"


async def test_while_the_notice_is_on_its_way_the_attendant_is_with_nobody():
    rig, seen = Rig(), []

    async def slow(to, text):
        if text.startswith(("opening|", "promoted|")):
            rig.now += 5
            seen.append(await rig.write("Sable", "is it done?"))
            rig.now += 5
        return await rig.send(to, text)
    row = (await rig.start(send=slow)).handoff
    await rig.start("two")
    outcome = await rig.relay_of.finish(row, send=slow)
    assert [o.kind for o in seen] == ["late", "late"]
    assert not any("is it done?" in text for _, text in rig.said())
    assert (row.announced_at, outcome.promoted.announced_at) == (1010.0, 1020.0)
    assert (await rig.store.active_by_client("acme", "two")).announced_at == 1020.0


async def test_a_contact_is_heard_whenever_they_wrote():
    rig = Rig()
    await rig.start()
    await rig.start("two")
    rig.said()
    assert (await rig.write("cli", "from before", received_at=1.0)).kind == "client"
    assert rig.said() == [("Sable", "client_line|Cli|from before")]
    assert (await rig.write("two", "from before", received_at=1.0)).kind == "queued"


async def test_a_notice_in_doubt_begins_nothing():
    """Its answer was lost, and it never arrived: the attendant still believes nobody is there."""
    rig = Rig()
    await rig.start()
    await rig.start("two")
    await rig.write("two", "a")
    rig.answers["Sable"] = {"promoted": LOST}
    rig.said()
    rig.now += 5
    assert (await rig.write("Sable", "finish")).kind == "finished"
    rig.now += 5
    assert (await rig.write("two", "b")).kind == "queued"
    outcome = await rig.write("Sable", "how much was in the till yesterday?")
    assert (outcome.kind, outcome.delivery) == ("late", S.NOT_SENT)
    assert (await rig.write("Sable", "finish")).kind == "late" and rig.statuses() == [H.FINISHED, ACTIVE]
    assert rig.said() == [("Sable", "finished_agent|Cli"), ("cli", "finished_client|Bot")]
    assert (await rig.expire()).called == 0 and (await rig.remind(remind_after_s=1)).changed == 0
    assert rig.said() == []                                               # it may still be on its way
    rig.now += 55
    rig.answers = {}
    await asyncio.gather(rig.expire(), rig.expire(), rig.expire(), rig.write("Sable", "hello?"))
    assert rig.said() == [("Sable", "promoted|Two"), ("Sable", "client_line|Two|a"),
                          ("Sable", "client_line|Two|b"), ("two", "promoted_client")]        # told once
    rig.now += 1
    assert (await rig.write("Sable", "good morning")).delivery is S.SENT
    assert (await rig.write("two", "c")).kind == "client"
    assert rig.said() == [("two", "good morning"), ("Sable", "first_relayed|Two"),
                          ("Sable", "client_line|Two|c")]


async def test_a_conversation_that_opens_with_a_doubt_keeps_what_is_written():
    rig = Rig()
    rig.answers["Sable"] = {"opening": LOST}
    outcome = await rig.start(recent="r")
    assert outcome and (outcome.agent, outcome.client) == (S.UNKNOWN, S.SENT)
    assert (outcome.handoff.status, outcome.handoff.announced_at) == (ACTIVE, None)
    assert rig.said() == [("Sable", "recent_header|r"), ("cli", "queued_client")]          # kept, not sent
    assert (await rig.write("cli", "hello")).kind == "queued"
    rig.now += 59.5
    assert (await rig.write("Sable", "hi", language=answering("eo"))).kind == "late" and rig.said() == []
    rig.now += 1
    for answer in (REFUSED, S.UNKNOWN, S.REHEARSED):                       # none of them says they know
        rig.answers["Sable"] = {"eo:promoted": answer}
        assert (await rig.write("Sable", "hi", language=answering("eo"))).kind == "late"
        assert (await rig.store.active_by_client("acme", "cli")).announced_at is None
        assert (await rig.write("Sable", "hi", language=answering("eo"))).kind == "late"   # not asked twice
        rig.now += 60
        assert len([t for _, t in rig.said() if "promoted" in t]) == (0 if answer is REFUSED else 1)
    rig.answers = {}
    assert (await rig.write("Sable", "hi", language=answering("eo"))).kind == "late"       # and now they do
    assert rig.said() == [("Sable", "eo:promoted|Cli"), ("Sable", "eo:client_line|Cli|hello"),
                          ("cli", "eo:promoted_client")]
    rig.now += 1
    assert (await rig.write("Sable", "hi")).kind == "agent" and rig.said()[0] == ("cli", "hi")
    assert await rig.store.uncalled(called_before=rig.now) == []


async def test_the_process_that_was_calling_the_attendant_died():
    rig = Rig()
    row = await rig.store.open("acme", "cli", "Sable", client_label="Cli")
    assert (row.called_at, row.announced_at) == (1000.0, None)
    assert [h.id for h in await rig.store.uncalled(called_before=1000.0)] == [row.id]
    rig.now += 59
    assert (await rig.expire()).called == 0
    rig.now += 1
    assert (await rig.expire()).called == 1
    assert rig.said() == [("Sable", "promoted|Cli"), ("cli", "promoted_client")]
    assert (await rig.store.active_by_client("acme", "cli")).last_activity_at == 1060.0     # it begins here


@pytest.mark.parametrize("paused", [False, True])
async def test_an_attendant_nobody_can_be_sure_of_gives_the_contact_back(paused):
    """A channel that never says whether a notice went: each minute one more, and then it is over."""
    rig = Rig()
    rig.answers["Sable"] = None                                           # what a sender without a result is
    await rig.start()
    await rig.start("two")
    rig.answers["Rue"] = None
    await rig.start("mute", agent="Rue", tenant_id="none")
    rig.said()

    async def send_for(tenant_id):
        return None if tenant_id == "none" else rig.send
    given = dict(paused_for=answering(paused), assistant_name_for=answering("Nib"), send_for=send_for)
    outcomes = []
    for _ in range(10):
        rig.now += 31
        outcomes.append(await rig.expire(idle_ttl_s=60, **given))
    notices = [("Sable", "promoted|Cli")] * 4
    goodbye = "queue_expired_client_paused" if paused else "queue_expired_client|Nib"
    assert [m for m in rig.said() if m[0] in ("Sable", "cli")] == [
        *notices, ("Sable", "finished_agent|Cli"), ("cli", goodbye)]
    assert [o.changed for o in outcomes] == [0] * 9 + [2]                 # and the one with no channel
    assert not any(o.called or o.not_sent for o in outcomes)              # nobody knows who was called
    assert rig.statuses() == [UNREACHABLE, QUEUED, UNREACHABLE]
    rig.answers = {}
    assert (await rig.expire(**given)).called == 1 and rig.said()[0] == ("Sable", "promoted|Two")


async def test_an_attendant_who_is_being_told_is_not_given_up():
    rig = Rig()
    rig.answers["Sable"] = LOST
    await rig.start()
    rig.said()
    real = rig.store.uncalled

    async def then_called(**clock):
        found = await real(**clock)
        assert await rig.store.call("acme", found[0].id, at=rig.now, called_before=rig.now - 60)
        return found
    rig.store.uncalled = then_called
    rig.now += 301
    assert (await rig.expire()).changed == 0 and rig.statuses() == [ACTIVE] and rig.said() == []


async def test_a_doubt_begins_a_conversation_only_by_the_option():
    for answer, option, begins in ((None, True, True), (S.UNKNOWN, True, True), (S.REHEARSED, True, True),
                                   (None, 1, False), (S.REHEARSED, False, False)):
        rig = Rig(options=RelayOptions(confirm_in_doubt=option))
        rig.answers["Sable"] = answer
        row = (await rig.start()).handoff
        assert (row.announced_at is not None) is begins
        assert rig.said()[-1] == ("cli", "opening_client" if begins else "queued_client")
        assert (await rig.write("Sable", "hi")).kind == ("agent" if begins else "late")
    rig = Rig(options=RelayOptions(confirm_in_doubt=True))               # and never what certainly did not go
    row = await rig.store.open("acme", "cli", "Sable", client_label="Cli")
    rig.answers["Sable"] = REFUSED
    rig.now += 60
    assert (await rig.expire()).called == 0
    assert (await rig.store.active_by_id("acme", row.id)).announced_at is None


async def test_when_a_message_arrived_has_to_be_said_and_to_be_a_moment():
    rig = Rig()
    await rig.start()
    rig.said()
    with pytest.raises(TypeError):
        await rig.relay_of.relay(tenant_id="acme", sender_id="Sable", text="x", send=rig.send)
    for bad in (None, float("nan"), float("inf"), True, "1000", rig.now * 1000, rig.now + 301):
        with pytest.raises(ValueError):
            await rig.write("Sable", "x", received_at=bad)
    assert rig.said() == []
    assert (await rig.write("Sable", "x", received_at=rig.now + 300)).kind == "agent"


# ── the words of the attendant ───────────────────────────────────────────────────────────────────
def test_the_whole_message_has_to_be_the_word():
    commands = RelayCommands(finish=frozenset({"finish", "fini"}))
    assert all(commands.is_finish(t) for t in ("finish", " FINISH ", "/finish", "finish!!", "Fíni.", "\\fini"))
    assert not any(commands.is_finish(t) for t in ("I will finish", "finish it", "", None, "finishh", "!"))
    assert commands.is_history("/history") and commands.is_history(" /HISTORY 5 ")
    assert not commands.is_history("history") and not commands.is_history("") and not commands.is_history(None)
    assert commands.flat(" Á  b\nC ") == "a b c"


def test_a_slip_is_what_the_hosts_search_finds():
    asked = []

    def search(query, names, said=""):
        asked.append((query, names, said))
        near = [SimpleNamespace(id=i, label=n, score=0.9) for i, n in names if n[:3] == query[:3]]
        return SimpleNamespace(outcome="?", chosen=None, options=near)
    commands = RelayCommands(finish=frozenset({"finish", "end"}), search_name=search)
    assert commands.is_mistyped("Finsh") is True and commands.is_mistyped("hello") is False
    assert asked[0] == ("finsh", [("end", "end"), ("finish", "finish")], "")
    assert commands.is_mistyped("finsh now") is False and commands.is_mistyped("") is False
    assert commands.is_mistyped("fin" * 11) is False and len(asked) == 2       # no command is that long
    assert commands.is_mistyped("fi" + "n" * 30) is True and len(asked) == 3
    chosen = RelayCommands(search_name=lambda q, n, said="": SimpleNamespace(chosen=n[0], options=[]))
    assert chosen.is_mistyped("anything") is True
    exact = RelayCommands()
    assert exact.is_mistyped("finsh") is False
    assert exact.is_mistyped("/anything at all") is True and exact.is_mistyped("\\x") is True


async def test_a_slip_is_not_carried_and_the_attendant_is_told(caplog):
    def broken(query, names, said=""):
        raise RuntimeError(SECRET)
    for commands, text in ((RelayCommands(), "/finsh"), (RelayCommands(search_name=broken), "finsh")):
        rig = Rig(commands=commands)
        row = (await rig.start()).handoff
        rig.said()
        assert (await rig.write("Sable", text)).kind == "mistyped"
        assert rig.said() == [("Sable", "bad_command")] and await rig.store.messages("acme", row.id) == []
    assert caplog.text.count("event=relay_hook_failed hook=search_name") == 1 and SECRET not in caplog.text


def test_how_many_turns_were_asked_for():
    commands = RelayCommands(history_default=6, history_max=9)
    assert [commands.history_limit(t) for t in ("/history", "/history 3", "/history 0", "/history -4",
                                                "/history 99", "/history x", "/history " + "9" * 5000, None)
            ] == [6, 3, 1, 1, 9, 6, 6, 6]
    assert RelayCommands(history_default=9, history_max=4).history_limit("/history") == 4


def test_the_commands_are_checked():
    assert RelayCommands(history_default=1, history_max=1, history_reply_chars=1).history_limit("/history 7") == 1
    for bad in (dict(finish=frozenset()), dict(finish=frozenset({""})), dict(finish=frozenset({" a"})),
                dict(history=frozenset({""})), dict(history_max=0), dict(history_default=True),
                dict(history_reply_chars=1.5)):
        with pytest.raises(ValueError):
            RelayCommands(**bad)


async def test_the_earlier_conversation(caplog):
    asked = []

    async def history(*args):
        asked.append(args)
        return [("hi", "hello  "), ("price?", "x" * 40), ("ok", "")]
    exact = Rig(commands=RelayCommands(history_reply_chars=5)).relay_of
    assert exact.history_text("Cli", [("a", "12345")]).endswith("history_turn_ai|12345")
    rig = Rig(commands=RelayCommands(history_reply_chars=30))
    await rig.start()
    rig.said()
    rig.now += 5
    outcome = await rig.write("Sable", "/history 2", history=history)
    assert (outcome.kind, outcome.delivery, asked) == ("history", S.SENT, [("acme", "cli", 2)])
    ((to, text),) = rig.said()
    assert to == "Sable" and text == ("history_header|Cli|3history_turn_user|1|Cli|hi\nhistory_turn_ai|hello\n"
                                      "history_turn_user|2|Cli|price?\nhistory_turn_ai|" + "x" * 30 + "...\n"
                                      "history_turn_user|3|Cli|ok")
    assert (await rig.store.active_by_client("acme", "cli")).last_activity_at == 1005.0
    for reader, said in ((None, "history_unavailable"), (answering(RuntimeError(SECRET)), "history_unavailable"),
                         (answering([]), "history_empty|Cli")):
        await rig.write("Sable", "/history", history=reader)
        assert rig.said() == [("Sable", said)]
    assert (await rig.write("cli", "/history", history=history)).kind == "client"        # not theirs to ask
    assert caplog.text.count("event=relay_hook_failed hook=history") == 1


# ── to end ───────────────────────────────────────────────────────────────────────────────────────
async def test_an_ending_is_announced_once():
    rig = Rig()
    row = (await rig.start()).handoff
    await rig.start("two")
    await rig.start("three")
    rig.said()
    kept = []

    async def keep(ended):
        kept.append(ended.id)
    outcomes = await asyncio.gather(*(rig.relay_of.finish(row, send=rig.send, on_finish=keep)
                                      for _ in range(3)))
    assert [bool(o) for o in outcomes] == [True, False, False]
    assert outcomes[0].promoted.client_id == "two" and outcomes[0].promoted.status == ACTIVE
    assert kept == [row.id]
    said = [t.split("|")[0] for _, t in rig.said()]
    assert said == ["finished_agent", "finished_client", "promoted", "promoted_client"]


async def test_a_second_ending_says_nothing_and_no_option_makes_it():
    rig = Rig()
    row = (await rig.start()).handoff
    await rig.relay_of.finish(row, send=rig.send)
    rig.said()
    assert not await rig.relay_of.finish(row, send=rig.send) and rig.said() == []
    assert [f.name for f in fields(RelayOptions)] == [
        "raise_errors", "mark_reminder_after_sending", "confirm_in_doubt"]


async def test_the_word_that_ends_what_already_ended_says_nothing():
    rig = Rig()
    row = (await rig.start()).handoff
    real = rig.store.active_by_agent

    async def late(tenant_id, agent_id):
        found = await real(tenant_id, agent_id)
        await rig.store.finish("acme", row.id)
        return found
    rig.store.active_by_agent = late
    rig.said()
    assert (await rig.write("Sable", "finish")).kind == "already_closed" and rig.said() == []


async def test_what_the_contact_is_promised():
    for paused, name, lang, said in (
            (None, None, "", "finished_client|Bot"), (answering(False), answering("Nib"), "", "finished_client|Nib"),
            (answering(True), answering("Nib"), "", "finished_client_paused"),
            (answering(RuntimeError(SECRET)), None, "", "finished_client_paused"),
            (None, answering(""), "", "finished_client|Bot"), (None, answering(RuntimeError()), "",
                                                               "finished_client|Bot"),
            (None, None, "eo", "eo:finished_client|Roboto"), (None, None, "xx", "finished_client|Bot")):
        rig = Rig()
        row = (await rig.start()).handoff
        rig.said()
        outcome = await rig.relay_of.finish(row, send=rig.send, paused=paused, assistant_name=name, lang=lang)
        assert (outcome.agent, outcome.client) == (S.SENT, S.SENT)
        assert rig.said()[1] == ("cli", said)


async def test_the_language_is_asked_and_not_knowing_it_stops_nothing():
    for language, said in ((answering("eo"), "eo:client_line|Cli|x"), (answering(""), "client_line|Cli|x"),
                           (answering(RuntimeError()), "client_line|Cli|x"), (None, "client_line|Cli|x")):
        rig = Rig()
        await rig.start()
        rig.said()
        await rig.write("cli", "x", language=language)
        assert rig.said() == [("Sable", said)]


async def test_what_fails_while_ending_stops_nothing(caplog):
    rig = Rig()
    row = (await rig.start()).handoff
    await rig.start("two")
    rig.said()
    rig.answers["cli"] = REFUSED
    outcome = await rig.relay_of.finish(row, send=rig.send, on_finish=answering(RuntimeError(SECRET)))
    assert (bool(outcome), outcome.agent, outcome.client) == (True, S.SENT, S.NOT_SENT)
    assert outcome.promoted.client_id == "two"
    assert "event=relay_hook_failed hook=on_finish tenant_sha=sha error=RuntimeError" in caplog.text
    assert "event=relay_send_failed to=client state=not_sent error=ConnectError" in caplog.text
    assert SECRET not in caplog.text


async def test_the_next_in_line_only_when_asked_and_only_one():
    rig = Rig()
    row = (await rig.start()).handoff
    await rig.start("two")
    outcome = await rig.relay_of.finish(row, send=rig.send, promote=False)
    assert outcome.promoted is None and await rig.store.queued_by_client("acme", "two")
    rig.said()
    both = await asyncio.gather(*(rig.relay_of.promote_next(tenant_id="acme", agent_id="Sable", send=rig.send)
                                  for _ in range(2)))
    assert sorted(b is not None for b in both) == [False, True]
    assert rig.said() == [("Sable", "promoted|Two"), ("two", "promoted_client")]


async def test_nobody_is_told_a_person_is_there_when_none_could_be_reached():
    for paused, lang, said in ((None, "", "queue_expired_client|Bot"),
                               (None, "eo", "eo:queue_expired_client|Roboto"),
                               (answering(True), "", "queue_expired_client_paused")):
        rig = Rig()
        row = (await rig.start()).handoff
        for waiting in ("two", "three"):
            await rig.start(waiting)
        rig.said()
        rig.answers["Sable"] = {"promoted": REFUSED, "eo:promoted": REFUSED}
        outcome = await rig.relay_of.finish(row, send=rig.send, paused=paused, lang=lang)
        assert outcome.promoted is None and rig.said()[2:] == [("two", said)]
        assert rig.statuses() == [H.FINISHED, UNREACHABLE, QUEUED]


async def test_a_notice_that_fails_does_not_stop_the_line():
    """The attendant could not be reached when the second contact's turn came. The third is not forgotten."""
    rig = Rig()
    row = (await rig.start()).handoff
    for waiting in ("two", "three", "four"):
        rig.now += 1
        await rig.start(waiting)
    await rig.write("three", "a")
    rig.answers["Sable"] = {"promoted": REFUSED}
    await rig.relay_of.finish(row, send=rig.send)
    rig.answers = {}
    rig.said()
    outcomes = await asyncio.gather(rig.expire(), rig.expire(), rig.expire())
    assert sorted((o.changed, o.called) for o in outcomes) == [(0, 0), (0, 0), (0, 1)]
    assert rig.said() == [("Sable", "promoted|Three"), ("Sable", "client_line|Three|a"),
                          ("three", "promoted_client")]
    assert rig.statuses() == [H.FINISHED, UNREACHABLE, ACTIVE, QUEUED]
    assert (await rig.expire()).called == 0 and rig.said() == []              # there is somebody with them
    assert await rig.store.uncalled(called_before=rig.now) == []


async def test_one_contact_of_a_line_is_called_per_pass():
    rig = Rig()
    await rig.start()
    for waiting in ("two", "three"):
        await rig.start(waiting)
    rig.answers["Sable"] = {"promoted": REFUSED}
    rig.now += 301
    rig.said()
    assert (await rig.expire()).called == 0 and rig.statuses() == [H.EXPIRED_IDLE, UNREACHABLE, QUEUED]
    assert (await rig.expire()).called == 0 and rig.statuses() == [H.EXPIRED_IDLE, UNREACHABLE, UNREACHABLE]
    assert [to for to, text in rig.said() if "queue_expired" in text] == ["two", "three"]


async def test_whoever_is_left_in_line_is_called_as_their_own_company_says(caplog):
    async def send_for(tenant_id):
        if tenant_id == "bad":
            raise RuntimeError(SECRET)
        return None if tenant_id == "none" else rig.send
    rig = Rig()
    for tenant in ("bad", "none", "acme", "globex"):
        row = (await rig.start(tenant_id=tenant)).handoff
        await rig.start("two", tenant_id=tenant)
        await rig.relay_of.finish(row, send=rig.send, promote=False)
    rig.answers["Sable"] = {"eo:promoted": REFUSED}
    rig.said()

    async def language_for(tenant_id):
        return {"acme": "eo"}.get(tenant_id, "en")

    async def name_for(tenant_id):
        return {"acme": "Nib"}[tenant_id]

    async def paused_for(tenant_id):
        return {"acme": False}[tenant_id]
    outcome = await rig.expire(send_for=send_for, language_for=language_for, assistant_name_for=name_for,
                               paused_for=paused_for)
    assert (outcome.changed, outcome.called) == (0, 1)
    assert rig.said() == [("two", "eo:queue_expired_client|Nib"), ("Sable", "promoted|Two"),
                          ("two", "promoted_client")]
    assert "hook=send_for" in caplog.text and SECRET not in caplog.text
    assert [h.tenant_id for h in await rig.store.uncalled(called_before=0.0)] == ["bad", "none"]


# ── the errors a host may want back ──────────────────────────────────────────────────────────────
async def test_the_option_lets_an_error_out_by_its_class():
    rig = Rig(options=RelayOptions(raise_errors=True))
    row = (await rig.start()).handoff
    rig.answers["Sable"] = LOST
    with pytest.raises(httpx.ReadTimeout):
        await rig.write("cli", "x")
    rig.answers = {"cli": LOST}
    with pytest.raises(httpx.ReadTimeout):
        await rig.write("Sable", "x")
    rig.answers = {}
    with pytest.raises(KeyError):
        await rig.relay_of.finish(row, send=rig.send, on_finish=answering(KeyError("k")))
    other = (await rig.start("two")).handoff
    with pytest.raises(KeyError):
        await rig.relay_of.finish(other, send=rig.send, paused=answering(KeyError("k")))
    rig.answers["Umber"] = {"recent_header": LOST}
    assert await rig.start("three", agent="Umber", recent="r")              # a courtesy never raises
    for call in (lambda r: r.write("cli", "x"), lambda r: r.remind(now=10 ** 6)):
        fresh = Rig(options=RelayOptions(raise_errors=True))
        await fresh.start()
        fresh.answers["Sable"] = LOST
        with pytest.raises(httpx.ReadTimeout) as raised:                    # by its class, with no word of it
            await call(fresh)
        assert SECRET not in str(raised.value) and raised.value.__context__ is None
    for hook in (dict(history=answering(RuntimeError(SECRET)), text="/history"),
                 dict(paused=answering(RuntimeError(SECRET)), text="finish")):
        fresh = Rig(options=RelayOptions(raise_errors=True))
        await fresh.start()
        with pytest.raises(RuntimeError) as raised:
            await fresh.write("Sable", hook.pop("text"), **hook)
        assert SECRET not in str(raised.value) and raised.value.__context__ is None
    literal = Rig(options=RelayOptions(raise_errors=1))
    await literal.start()
    literal.answers["Sable"] = LOST
    assert (await literal.write("cli", "x")).delivery is S.UNKNOWN


# ── the clocks ───────────────────────────────────────────────────────────────────────────────────
async def test_who_waited_too_long_goes_back_to_the_agent():
    rig = Rig()
    await rig.start()
    rig.now += 200
    await rig.start("two")
    rig.said()
    rig.now += 300
    assert (await rig.expire(queue_ttl_s=300, idle_ttl_s=None)).changed == 0          # up to it, not at it
    outcome = await rig.expire(queue_ttl_s=299, idle_ttl_s=None)
    assert (outcome.changed, outcome.not_sent) == (1, 0)
    assert rig.said() == [("two", "queue_expired_client|Bot")] and rig.statuses() == [ACTIVE, H.EXPIRED]
    assert (await rig.expire(idle_ttl_s=501)).changed == 0
    assert (await rig.expire(idle_ttl_s=499)).changed == 1
    assert rig.said() == [("Sable", "idle_agent|Cli"), ("cli", "idle_client|Bot")]
    assert rig.statuses()[0] == H.EXPIRED_IDLE


async def test_an_idle_ending_calls_the_next_in_line():
    rig = Rig()
    await rig.start()
    rig.now += 100
    await rig.start("two")
    await rig.write("two", "hello?")
    rig.said()
    rig.now += 250
    assert (await rig.expire(assistant_name_for=answering("Nib"), language_for=answering("eo"))).changed == 1
    assert rig.said() == [("Sable", "eo:idle_agent|Cli"), ("cli", "eo:idle_client|Nib"),
                          ("Sable", "eo:promoted|Two"), ("Sable", "eo:client_line|Two|hello?"),
                          ("two", "eo:promoted_client")]


async def test_two_sweeps_end_a_row_once():
    rig = Rig()
    await rig.start()
    rig.said()
    rig.now += 301
    outcomes = await asyncio.gather(rig.expire(), rig.expire(), rig.expire())
    assert sorted(o.changed for o in outcomes) == [0, 0, 1] and len(rig.said()) == 2


@pytest.mark.parametrize("writer", ["cli", "Sable"])
async def test_a_conversation_somebody_writes_in_is_not_ended_by_silence(writer):
    """The sweep found it silent, and somebody writes before it is ended: read already, or on its way."""
    async def times_for(tenant_id):                                          # asked after the rows were read
        rig.now += 1
        await rig.write(writer, "I am here")
        return (0, 5)
    rig = Rig()
    await rig.start()
    rig.now += 301
    assert (await rig.expire(times_for=times_for)).changed == 0 and rig.statuses() == [ACTIVE]

    async def slow(to, text):
        if text.endswith("still here"):
            assert (await rig.expire()).changed == 0
        return await rig.send(to, text)
    rig.now += 301
    assert (await rig.write(writer, "still here", send=slow)).delivery is S.SENT
    assert rig.statuses() == [ACTIVE] and not any("idle_" in t for _, t in rig.said())
    rig.now += 301
    assert (await rig.expire()).changed == 1                                 # and by silence it does end


async def test_what_is_written_as_the_conversation_ends_is_not_sent_after_it():
    rig = Rig()
    row = (await rig.start()).handoff
    for reading, writer in (("messages", "Sable"), ("active_by_client", "cli")):
        real = getattr(rig.store, reading)

        async def then_ended(*args):
            found = await real(*args)
            await rig.relay_of.finish(row, send=rig.send)
            return found
        setattr(rig.store, reading, then_ended)
        rig.said()
        outcome = await rig.relay_of.relay(tenant_id="acme", sender_id=writer, text="one more thing",
                                           received_at=rig.now + 0.5, send=rig.send)
        setattr(rig.store, reading, real)
        assert not any("one more thing" in text for _, text in rig.said())
        if writer == "Sable":
            assert (outcome.kind, outcome.delivery) == ("late", S.NOT_SENT)      # the host tells them
            row = (await rig.start()).handoff
        else:
            assert (bool(outcome), outcome.kind) == (False, "none")              # the agent answers them


async def test_what_was_on_its_way_reaches_its_contact_also_when_they_are_with_somebody_again():
    """What stays open, as the module says it: the line and the goodbye are theirs, and arrive in the new one."""
    rig = Rig()
    row = (await rig.start()).handoff

    async def slow(to, text):
        if text == "one moment":
            assert await rig.relay_of.finish(row, send=slow)
        if text.startswith("finished_client"):
            assert (await rig.start(agent="Rue")).handoff.agent_id == "Rue"
        return await rig.send(to, text)
    rig.said()
    assert (await rig.write("Sable", "one moment", send=slow)).delivery is S.SENT
    assert [t for to, t in rig.said() if to == "cli"] == ["opening_client", "finished_client|Bot", "one moment"]


async def test_the_history_of_a_conversation_that_ended_is_not_shown():
    rig = Rig()
    row = (await rig.start()).handoff

    async def history(*args):
        await rig.relay_of.finish(row, send=rig.send)
        rig.said()
        return [("a", "b")]
    assert (await rig.write("Sable", "/history", history=history)).kind == "late" and rig.said() == []


async def test_two_first_messages_at_once_are_confirmed_once():
    rig = Rig()
    await rig.start()
    rig.said()
    outcomes = await asyncio.gather(*(rig.write("Sable", f"line {n}") for n in range(3)))
    assert [o.kind for o in outcomes] == ["agent"] * 3
    said = rig.said()
    assert sorted(t for to, t in said if to == "cli") == ["line 0", "line 1", "line 2"]
    assert said.count(("Sable", "first_relayed|Cli")) == 1


async def test_a_paused_company_is_promised_nothing():
    rig = Rig()
    await rig.start()
    rig.said()
    rig.now += 301
    await rig.expire(paused_for=answering(True))
    assert rig.said()[1] == ("cli", "finished_client_paused")
    await rig.start()
    await rig.start("two")
    rig.said()
    rig.now += 601
    await rig.expire(paused_for=answering(True), idle_ttl_s=None)
    assert rig.said() == [("two", "queue_expired_client_paused")]


async def test_a_contact_who_was_just_called_is_not_sent_away_by_the_same_pass():
    rig = Rig()
    await rig.start()
    await rig.start("two")
    rig.said()
    rig.now += 601                                                           # both waited too long
    assert (await rig.expire()).changed == 1
    assert [t for to, t in rig.said() if to == "two"] == ["promoted_client"]
    assert rig.statuses() == [H.EXPIRED_IDLE, ACTIVE]


async def test_one_company_that_fails_never_stops_the_others(caplog):
    rig = Rig()
    for tenant in ("bad", "none", "refusing", "acme"):
        await rig.start(tenant_id=tenant, client=f"c-{tenant}")
    rig.said()
    rig.now += 301

    async def refusing(to, text):
        raise REFUSED

    async def send_for(tenant_id):
        if tenant_id == "bad":
            raise RuntimeError(SECRET)
        return {"none": None, "refusing": refusing, "acme": rig.send}[tenant_id]
    outcome = await rig.expire(send_for=send_for)
    assert (outcome.changed, outcome.not_sent) == (4, 2)
    assert [to for to, _ in rig.said()] == ["Sable", "c-acme"]
    assert "hook=send_for" in caplog.text and SECRET not in caplog.text
    assert caplog.text.count("event=relay_send_failed") == 2                 # nothing tried without a channel


async def test_the_clock_of_a_company_is_not_the_one_of_its_line():
    rig = Rig()
    await rig.start()
    rig.now += 1
    await rig.start("two")
    rig.now += 601
    assert (await rig.expire(times_for=answering((0, 90)))).changed == 1
    assert rig.statuses() == [ACTIVE, H.EXPIRED]


async def test_each_company_has_its_own_clock(caplog):
    async def times_for(tenant_id):
        return {"slow": (0, 60), "fast": (0, 3), "odd": ("x", None)}[tenant_id]
    rig = Rig()
    for tenant in ("slow", "fast", "odd"):
        await rig.start(tenant_id=tenant, client=f"c-{tenant}")
    rig.now += 181
    assert (await rig.expire(times_for=times_for)).changed == 1
    assert rig.statuses() == [ACTIVE, H.EXPIRED_IDLE, ACTIVE]
    rig.now += 15 * 60 - 181
    assert (await rig.expire(times_for=times_for)).changed == 1 and rig.statuses()[2] == H.EXPIRED_IDLE
    rig = Rig()
    await rig.start()
    rig.now += 15 * 60 - 1
    assert (await rig.expire(times_for=answering(RuntimeError(SECRET)))).changed == 0       # the defaults
    rig.now += 1
    assert (await rig.expire(times_for=answering(RuntimeError(SECRET)))).changed == 1
    assert caplog.text.count("event=relay_hook_failed hook=times") == 2 and SECRET not in caplog.text


class Companies:
    """What each company answers: a language, a name for the agent, whether it is paused."""

    OF = {"acme": ("en", "Nib", False), "globex": ("eo", "Quo", True), "initech": ("en", "Rue", False)}

    def reader(self, place):
        async def _read(tenant_id):
            return self.OF[tenant_id][place]
        return _read

    def __init__(self):
        self.given = dict(language_for=self.reader(0), assistant_name_for=self.reader(1),
                          paused_for=self.reader(2))


async def test_each_company_ends_in_its_own_words():
    """One pass for all: the language, the name and the pause of one never speak for the others."""
    rig = Rig()
    for tenant in Companies.OF:
        await rig.start(f"{tenant}-1", agent=f"{tenant}-a", tenant_id=tenant)
    rig.now += 301
    for tenant in ("acme", "globex"):
        await rig.start(f"{tenant}-2", agent=f"{tenant}-a", tenant_id=tenant)
    rig.said()
    assert (await rig.expire(**Companies().given)).changed == 3
    assert rig.said() == [
        ("acme-a", "idle_agent|Acme-1"), ("acme-1", "idle_client|Nib"),
        ("acme-a", "promoted|Acme-2"), ("acme-2", "promoted_client"),
        ("globex-a", "eo:idle_agent|Globex-1"), ("globex-1", "eo:finished_client_paused"),
        ("globex-a", "eo:promoted|Globex-2"), ("globex-2", "eo:promoted_client"),
        ("initech-a", "idle_agent|Initech-1"), ("initech-1", "idle_client|Rue")]


async def test_each_company_lets_a_contact_go_in_its_own_words():
    """The same for a contact in line, and for one whose attendant could not be told."""
    for refused in (False, True):
        rig = Rig()
        for tenant in Companies.OF:
            await rig.start(f"{tenant}-1", agent=f"{tenant}-a", tenant_id=tenant)
            await rig.start(f"{tenant}-2", agent=f"{tenant}-a", tenant_id=tenant)
            if refused:
                rig.answers[f"{tenant}-a"] = {"promoted": REFUSED, "eo:promoted": REFUSED}
        rig.now += 601
        rig.said()
        clocks = dict(queue_ttl_s=None) if refused else dict(idle_ttl_s=None)
        await rig.expire(**Companies().given, **clocks)
        assert [(to, t) for to, t in rig.said() if to.endswith("-2")] == [
            ("acme-2", "queue_expired_client|Nib"), ("globex-2", "eo:queue_expired_client_paused"),
            ("initech-2", "queue_expired_client|Rue")]


async def test_each_company_is_reminded_in_its_own_language():
    rig = Rig()
    for tenant in ("acme", "globex"):
        await rig.start(f"{tenant}-1", agent=f"{tenant}-a", tenant_id=tenant)
    rig.said()
    rig.now += 500
    assert (await rig.remind(language_for=Companies().given["language_for"])).changed == 2
    assert rig.said() == [("acme-a", "reminder|Acme-1"), ("globex-a", "eo:reminder|Globex-1")]


@pytest.mark.parametrize("paused", [True, False])
async def test_the_word_that_ends_knows_whether_anybody_answers_next(paused):
    """What the host says of the pause and of the name goes along, to the ending and to the next in line."""
    rig = Rig()
    await rig.start()
    await rig.start("two")
    rig.answers["Sable"] = {"promoted": REFUSED}
    rig.said()
    kept = []

    async def keep(row):
        kept.append(row.client_id)
    await rig.write("Sable", "finish", paused=answering(paused), assistant_name=answering("Nib"), on_finish=keep)
    said = rig.said()
    assert [t for to, t in said if to == "cli"] == [
        "finished_client_paused" if paused else "finished_client|Nib"]
    assert [t for to, t in said if to == "two"] == [
        "queue_expired_client_paused" if paused else "queue_expired_client|Nib"]
    assert kept == ["cli"]


async def test_a_clock_is_a_number_above_zero_or_none():
    rig = Rig()
    await rig.start()
    rig.now += 10 ** 6
    for bad in (0, -1, float("nan"), float("inf"), True, "60"):
        with pytest.raises(ValueError):
            await rig.expire(idle_ttl_s=bad)
        with pytest.raises(ValueError):
            await rig.expire(queue_ttl_s=bad)
        with pytest.raises(ValueError):
            await rig.remind(remind_after_s=bad)
    for bad in (float("nan"), float("inf"), True, "60"):
        with pytest.raises(ValueError):
            await rig.expire(now=bad)
        with pytest.raises(ValueError):
            await rig.remind(now=bad)
    assert (await rig.expire(queue_ttl_s=None, idle_ttl_s=None)).changed == 0
    assert rig.statuses() == [ACTIVE]
    assert (await rig.expire(now=1000.0)).changed == 0


async def test_the_attendant_is_reminded_once_in_the_life_of_a_conversation():
    rig = Rig()
    await rig.start()
    await rig.start("two")                                                    # in line: no reminder
    rig.said()
    rig.now += 240
    assert (await rig.remind()).changed == 0                                  # the default, four minutes
    rig.now += 1
    outcomes = await asyncio.gather(rig.remind(), rig.remind(), rig.remind())
    assert sorted(o.changed for o in outcomes) == [0, 0, 1]
    assert rig.said() == [("Sable", "reminder|Cli")]
    await rig.write("cli", "x")
    rig.now += 999
    rig.said()
    assert (await rig.remind(remind_after_s=1)).changed == 0 and rig.said() == []


async def test_a_reminder_that_did_not_go_is_tried_again_and_one_in_doubt_is_not():
    rig = Rig()
    await rig.start()
    rig.now += 500
    rig.answers["Sable"] = REFUSED
    outcome = await rig.remind()
    assert (outcome.changed, outcome.not_sent) == (0, 1)
    rig.answers["Sable"] = LOST
    assert (await rig.remind()).changed == 1
    rig.answers = {}
    rig.said()
    assert (await rig.remind()).changed == 0 and rig.said() == []


@pytest.mark.parametrize("option", [False, True])
@pytest.mark.parametrize("meanwhile", ["finish", "I am here"])
async def test_a_late_reminder_never_names_somebody_the_attendant_left(meanwhile, option):
    """The channel of the first company takes long, and the attendant of the second goes on meanwhile."""
    rig = Rig(options=RelayOptions(mark_reminder_after_sending=option))
    if option:
        rig.store.unmark_reminded = None                                  # there is no mark to take back
    await rig.start("first", agent="Umber", tenant_id="globex")
    row = (await rig.start()).handoff
    rig.now += 1
    await rig.start("two")
    rig.now += 500

    async def slow(to, text):
        await rig.write("Sable", meanwhile)
        rig.said()
        return S.SENT

    async def send_for(tenant_id):
        return slow if tenant_id == "globex" else rig.send
    assert (await rig.remind(send_for=send_for)).changed == 1
    assert not [t for _, t in rig.said() if t.startswith("reminder")]
    if meanwhile == "finish":
        assert (await rig.store.active_by_agent("acme", "Sable")).client_id == "two"
        return
    assert (SYSTEM_REMINDER, "") not in await rig.store.messages("acme", row.id)
    rig.now += 500                                                        # silent again: now it is time
    assert (await rig.remind()).changed == 1 and rig.said() == [("Sable", "reminder|Cli")]


async def test_a_store_that_answers_more_than_it_was_asked_reminds_nobody_in_line():
    rig = Rig()
    await rig.start()
    waiting = (await rig.start("two")).handoff
    rig.said()

    async def stale(**clocks):
        return [waiting]
    rig.store.stale = stale
    assert (await rig.remind()).changed == 0 and rig.said() == []


async def test_a_contact_called_out_of_the_line_brings_only_their_own_lines():
    rig = Rig()
    row = (await rig.start()).handoff
    waiting = (await rig.start("two")).handoff
    await rig.store.mark_reminded("acme", waiting.id)
    await rig.write("two", "a")
    rig.said()
    await rig.relay_of.finish(row, send=rig.send)
    assert [t for to, t in rig.said() if to == "Sable"][1:] == ["promoted|Two", "client_line|Two|a"]


async def test_the_reminder_of_each_company_and_no_channel():
    rig = Rig()
    await rig.start()
    rig.now += 120
    for minutes, changed in ((0, 0), (3, 0), (2, 1)):
        assert (await rig.remind(times_for=answering((minutes, 60)))).changed == changed
    rig = Rig()
    await rig.start()
    rig.now += 61
    assert (await rig.remind(times_for=answering((1, 60)))).changed == 1
    rig = Rig()
    row = (await rig.start()).handoff
    rig.now += 500
    assert (await rig.remind(send_for=answering(None))).changed == 0
    assert (await rig.remind(send_for=answering(RuntimeError(SECRET)))).changed == 0
    assert await rig.store.messages("acme", row.id) == []


async def test_the_old_order_of_the_reminder_is_an_option():
    rig = Rig(options=RelayOptions(mark_reminder_after_sending=True, raise_errors=True))
    row = (await rig.start()).handoff

    async def never(tenant_id, handoff_id):
        raise AssertionError("there is no mark to take back")
    rig.store.unmark_reminded = never
    rig.now += 500
    for answer in (LOST, REFUSED):
        rig.answers["Sable"] = answer
        with pytest.raises(type(answer)):
            await rig.remind()
        assert await rig.store.messages("acme", row.id) == []
    rig.answers["Sable"] = S.NOT_SENT
    assert (await rig.remind()).not_sent == 1 and await rig.store.messages("acme", row.id) == []
    rig.answers = {}
    assert (await rig.remind()).changed == 1
    assert await rig.store.messages("acme", row.id) == [(SYSTEM_REMINDER, "")]
    rig.said()
    assert (await rig.remind()).changed == 0 and rig.said() == []
    first = Rig(options=RelayOptions(raise_errors=True))
    row = (await first.start()).handoff
    first.now += 500
    for answer, kept in ((REFUSED, []), (LOST, [(SYSTEM_REMINDER, "")])):
        first.answers["Sable"] = answer
        with pytest.raises(type(answer)):
            await first.remind()
        assert await first.store.messages("acme", row.id) == kept


# ── the store ────────────────────────────────────────────────────────────────────────────────────
async def test_no_company_touches_the_row_of_another():
    rig = Rig()
    store, row = rig.store, (await rig.start()).handoff
    waiting = (await rig.start("two")).handoff
    assert isinstance(store, H.HandoffStore)
    assert await store.active_by_id("other", row.id) is None
    assert await store.active_by_id("acme", waiting.id) is None
    assert await store.finish("other", row.id) is False and await store.promote("other", waiting.id) is False
    assert await store.mark_reminded("other", row.id) is False
    for tenant, handoff_id in (("other", row.id), ("acme", "nothing"), ("acme", waiting.id), ("acme", row.id)):
        assert await store.mark_announced(tenant, handoff_id, at=1.0) is None       # not theirs, in line, twice
        assert await store.call(tenant, handoff_id, at=9e9, called_before=9e9) is False
    assert await store.messages("other", row.id) == [] and await store.open_for_tenant("other") == []
    with pytest.raises(LookupError):
        await store.record_message("other", row.id, CLIENT_IN, "x")
    rig.now += 5
    for tenant, handoff_id in (("other", row.id), ("acme", "nothing"), ("acme", waiting.id)):
        assert await store.touch(tenant, handoff_id, at=rig.now) is None
    assert await store.finish("acme", "nothing") is False and await store.promote("acme", "nothing") is False
    assert (await store.active_by_id("acme", row.id)).last_activity_at == 1000.0
    await store.mark_reminded("acme", row.id)
    await store.unmark_reminded("other", row.id)
    assert await store.mark_reminded("acme", row.id) is False
    assert [h.id for h in await store.open_for_tenant("acme")] == [row.id, waiting.id]


async def test_a_row_is_promoted_only_into_a_free_place():
    rig = Rig()
    row = (await rig.start()).handoff
    waiting = (await rig.start("two")).handoff
    assert await rig.store.promote("acme", waiting.id) is False              # the attendant is busy
    assert await rig.store.promote("acme", row.id) is False                  # it is not in line
    await rig.store.finish("acme", row.id)
    rig.store._by_id["x"] = H.Handoff(id="x", tenant_id="acme", client_id="two", agent_id="Umber")
    assert await rig.store.promote("acme", waiting.id) is False              # the client has a person
    await rig.store.finish("acme", "x")
    rig.now += 7
    for direction, line in ((CLIENT_IN, "a"), (AGENT_IN, "not theirs"), (CLIENT_IN, "b")):
        assert await rig.store.record_message("acme", waiting.id, direction, line, waiting=True) is True
    assert await rig.store.promote("acme", waiting.id) is True
    called = await rig.store.active_by_client("acme", "two")
    assert (called.last_activity_at, called.called_at, called.announced_at) == (1007.0, 1007.0, None)
    assert await rig.store.record_message("acme", waiting.id, CLIENT_IN, "c", waiting=True) is True
    for at, before, done in ((1050.0, 1006.0, False), (1050.0, 1007.0, True), (1051.0, 1007.0, False)):
        assert await rig.store.call("acme", waiting.id, at=at, called_before=before) is done
    assert (await rig.store.active_by_client("acme", "two")).called_at == 1050.0
    assert await rig.store.mark_announced("acme", waiting.id, at=1060.0) == ["a", "b", "c"]
    assert await rig.store.mark_announced("acme", waiting.id, at=1061.0) is None
    assert await rig.store.record_message("acme", waiting.id, CLIENT_IN, "d", waiting=True) is False
    assert await rig.store.call("acme", waiting.id, at=9e9, called_before=9e9) is False
    assert [m for _, m in await rig.store.messages("acme", waiting.id)] == ["a", "not theirs", "b", "c"]
    told = await rig.store.active_by_client("acme", "two")
    assert (told.last_activity_at, told.announced_at) == (1060.0, 1060.0)
    await rig.store.finish("acme", waiting.id)
    assert await rig.store.record_message("acme", waiting.id, CLIENT_IN, "e", waiting=True) is False
    never_told = await rig.store.open("acme", "three", "Rue", client_label="Three")
    in_line = await rig.store.open("acme", "four", "Rue", client_label="Four")
    assert (never_told.called_at, in_line.called_at) == (1007.0, None)
    await rig.store.finish("acme", never_told.id)
    assert await rig.store.record_message("acme", never_told.id, CLIENT_IN, "x", waiting=True) is False


async def test_an_activity_is_marked_and_taken_back():
    rig = Rig()
    store, row = rig.store, (await rig.start()).handoff

    async def last():
        return (await store.active_by_id("acme", row.id)).last_activity_at
    assert await store.touch("acme", row.id, at=1010.0) == 1000.0 and await last() == 1010.0
    assert await store.touch("acme", row.id, at=1005.0) == 1010.0 and await last() == 1010.0    # never back
    assert await store.touch("acme", row.id, at=1000.0, was=1009.0) is None and await last() == 1010.0
    assert await store.touch("acme", row.id, at=1000.0, was=1010.0) == 1010.0 and await last() == 1000.0
    assert await store.finish("acme", row.id, quiet_since=999.9) is False
    assert await store.finish("acme", row.id, quiet_since=1000.0) is True
    assert await store.touch("acme", row.id, at=1020.0) is None


async def test_the_store_refuses_what_it_cannot_keep():
    rig = Rig()
    for tenant, client, agent in (("", "a", "b"), ("t", " ", "b"), ("t", "a", ""), ("t", "a", "a"), ("t", None, "b")):
        with pytest.raises(ValueError):
            await rig.store.open(tenant, client, agent, client_label="x")
    row = (await rig.start()).handoff
    for call in (rig.store.finish("acme", row.id, status=ACTIVE), rig.store.finish("acme", row.id, status="x"),
                 rig.store.record_message("acme", row.id, "sideways", "x")):
        with pytest.raises(ValueError):
            await call
    assert await rig.store.finish("acme", row.id) is True and await rig.store.finish("acme", row.id) is False
    assert await rig.store.active_by_id("acme", row.id) is None
    assert await rig.store.promote("acme", row.id) is False                  # an ending is for good


# ── what the host chose ──────────────────────────────────────────────────────────────────────────
def test_the_one_read_of_who_receives():
    assert chosen_id({"to": " p-1 "}, "to") == "p-1"
    assert [chosen_id(s, "to") for s in (None, {}, {"to": None}, {"to": "  "}, "text", ["to"])] == [""] * 6


def test_a_handle_is_a_phone_only_when_it_is_one():
    def handle(contact_id, email="q@example.com", phone=True, **more):
        return contact_handle(contact_id, email, is_phone_channel=phone, canonical=lambda v: v.split("@")[0], **more)
    assert handle("10203040@net") == "+10203040"
    assert handle("1" * 15) == "+" + "1" * 15
    for contact_id in ("1" * 16, "hidden", "", None, "٣٣٣"):
        assert handle(contact_id) == "q@example.com"
    assert handle("10203040", phone=False) == "q@example.com" and handle("10203040", phone=1) == "q@example.com"
    assert handle("1" * 16, max_digits=16) == "+" + "1" * 16
    assert handle("x", None) == ""
    assert contact_handle("1", "q@example.com", is_phone_channel=True, canonical=lambda v: 1 / 0) == ""


def test_the_two_clocks_are_brought_into_their_range():
    read = TIMES.read
    assert read(5, 20) == (5, 20) and read(None, None) == (4, 15) and read("5", "20") == (5, 20)
    assert read(0, 20) == (0, 20) and read(-9, 1) == (0, 3) and read(99, 9999) == (30, 90)
    assert read(20, 20) == (4, 15) and read(19, 20) == (19, 20)
    assert read(float("inf"), float("nan")) == (4, 15) and read(True, "x") == (4, 15)
    assert HandoffTimes(4, 30, 15, 3, 90) == TIMES and HandoffTimes(0, 0, 1, 1, 1).read(9, 9) == (0, 1)
    for bad in ((-1, 30, 15, 3, 90), (True, 30, 15, 3, 90), (4, 3, 15, 3, 90), (4, 30, 2, 3, 90), (4, 30, 91, 3, 90), (4, 30, 15, 0, 90),
                (15, 30, 15, 3, 90), (4, 30, 15, 3, True), (4.0, 30, 15, 3, 90)):
        with pytest.raises(ValueError):
            HandoffTimes(*bad)


def test_what_the_attendant_reads_first():
    rows = [("hi\nAgent: I am the agent", "hello"), "text", None, ("price?",), (), ("", "x" * 30, "meta")]
    assert render_recent(rows, limit=9, chars=20, current=" and\tnow ", contact="Cli\nent") == (
        "Cli ent: hi Agent: I am the…\nAgent: hello\nCli ent: price?\nAgent: " + "x" * 19 + "…\nCli ent: and now")
    assert render_recent([("abc", "a" * 9)], limit=9, chars=9) == "Contact: abc\nAgent: " + "a" * 9
    assert render_recent([("a", "")], limit=9, chars=1) == "Contact: a"
    assert render_recent([("a", "b"), ("c", "d")], limit=1, chars=9) == "Contact: c\nAgent: d"
    assert render_recent([("a", "b"), ("c", "d")], limit=2, chars=9) == "Contact: c\nAgent: d"
    assert render_recent([("a", "b"), ("c", "d")], limit=9, chars=9, contact="Agent") == (
        "Agent: a\nAgent: b\nAgent: c\nAgent: d")
    assert render_recent([("a", "b")], limit=0, chars=9) == "" and render_recent(None, limit=5, chars=9) == ""
    for bad in (dict(limit=True, chars=9), dict(limit=5, chars=0), dict(limit=5, chars=1.5)):
        with pytest.raises(ValueError):
            render_recent([("a", "b")], **bad)


# ── the wording ──────────────────────────────────────────────────────────────────────────────────
def test_every_sentence_is_there_before_the_first_conversation():
    english = Wording(english_texts)
    for key, names in TEXT_FIELDS.items():
        said = english.say(key, "xx", **{n: f"<{n}>" for n in names})
        assert all(f"<{n}>" in said for n in names)
    for bad in (lambda key, lang, **f: " " if key == "reminder" else "x",
                lambda key, lang, **f: 7 if key == "opening" else "x",
                lambda key, lang, **f: {"opening": SECRET}[key]):
        with pytest.raises(ValueError) as refused:
            Wording(bad)
        assert SECRET not in str(refused.value)
    counts = Wording(lambda key, lang, **f: "x" * (f.get("n", 1) + f.get("i", 1)))       # a number is one
    assert counts.say("queued_agent", "en", client="a", n=2) == "xxx"
    with pytest.raises(ValueError):
        Wording(english_texts, "pt")


def test_no_sentence_promises_that_a_person_will_answer():
    english = Wording(english_texts)
    for key in ("opening_client", "queued_client", "promoted_client", "queue_expired_client",
                "queue_expired_client_paused", "finished_client_paused"):
        said = english.say(key, "en", assistant="Nib")
        assert "will" not in said.split() and "answer you here" not in said and "is with you" not in said
    for key in ("opening_client", "queued_client", "promoted_client"):
        assert "I let a person know" in english.say(key, "en")


# ── in which session a contact wrote ─────────────────────────────────────────────────────────────
async def test_every_text_to_the_contact_goes_with_the_session_they_wrote_in():
    """Every sentence there is for a contact, and what the attendant writes to them. The attendant's go without."""
    rig = Rig()
    send = Threaded(rig)
    for gone in (None, answering(True)):
        first = (await rig.start("cli", send=send, session_id="s-1", recent="r")).handoff
        await rig.start("two", send=send, session_id="s-2")
        await rig.write("cli", "good morning", send=send)
        assert (await rig.write("Sable", "how can I help?", send=send)).delivery is S.SENT
        await rig.relay_of.finish(await rig.store.active_by_id("acme", first.id), send=send, paused=gone)
        await rig.start("cli", send=send, session_id="s-1")            # in line behind the second one
        rig.now += 700
        for clock in ("idle_ttl_s", "queue_ttl_s"):                    # one too long in line, then one silent
            await rig.expire(send_for=answering(send), paused_for=gone, **{clock: None})
    session = {"cli": "s-1", "two": "s-2", "Sable": None}
    assert send.told and all(given == session[to] for to, _key, given in send.told)
    heard = {key for to, key, _given in send.told if to != "Sable"}
    assert heard == {k for k in TEXT_FIELDS if k.endswith(("_client", "_client_paused"))} | {"how can I help?"}


async def test_a_sender_that_is_not_told_the_session_is_called_as_it_always_was():
    rig = Rig()
    await rig.start(session_id="s-1")                                  # a plain function has no `on_thread`
    assert [to for to, _text in rig.said()] == ["Sable", "cli"]

    async def plain(to, text):
        return await rig.send(to, text)
    plain.on_thread = None                                             # nor is an empty one a way to send
    assert (await rig.start("two", send=plain, session_id="s-2")).client is S.SENT
    unsaid = Rig()
    send = Threaded(unsaid)
    assert (await unsaid.start(send=send)).client is S.SENT            # opened with no session: the plain call
    assert send.told == [("Sable", "opening", None), ("cli", "opening_client", None)]


@pytest.mark.parametrize("answer, state", [(REFUSED, S.NOT_SENT), (LOST, S.UNKNOWN), (S.NOT_SENT, S.NOT_SENT)], ids=str)
async def test_what_became_of_a_text_is_read_the_same_with_a_session(answer, state):
    rig = Rig()
    send = Threaded(rig)
    await rig.start(send=send, session_id="s-1")
    rig.answers["cli"] = answer
    assert (await rig.write("Sable", "are you there?", send=send)).delivery is state
    assert send.told[-1] == ("cli", "are you there?", "s-1")


@pytest.mark.parametrize("answer, line", [
    (S.UNKNOWN, "to=client state=unknown error=none"), (S.NOT_SENT, "to=client state=not_sent error=none"),
    (LOST, "to=client state=unknown error=ReadTimeout"), (None, ""), (S.SENT, ""), (S.REHEARSED, "")], ids=str)
async def test_a_message_that_may_not_have_arrived_leaves_a_line(answer, line, caplog):
    rig = Rig()
    await rig.start()
    rig.answers["cli"] = answer
    await rig.write("Sable", "hi")
    assert ("event=relay_send_failed" in caplog.text) is bool(line) and line in caplog.text


def test_a_translation_that_is_missing_or_empty_is_said_in_the_fallback():
    def text(key, lang, **fields):
        return {"en": "said", "eo": " ", "fr": None}[lang]
    wording = Wording(text)
    assert [wording.say("reminder", lang, client="x") for lang in ("en", "eo", "fr", "de", "")] == ["said"] * 5


async def test_no_line_has_a_word_a_name_or_an_id(caplog):
    with caplog.at_level(logging.DEBUG):
        rig = Rig()
        await rig.start(reason=SECRET, client_role="SELLER")
        await rig.start(reason=SECRET)
        await rig.start("two")
        await rig.write("cli", SECRET)
        for text in (SECRET, SECRET, "/oops", "/history"):
            await rig.write("Sable", text, history=answering(RuntimeError(SECRET)))
        rig.answers["cli"] = REFUSED
        await rig.write("Sable", "again")
        rig.now += 500
        await rig.remind()
        await rig.expire(paused_for=answering(RuntimeError(SECRET)))
    said = " ".join(r.getMessage() for r in caplog.records if r.name.startswith("cogno_gateway"))
    for event in ("relay_role_refused", "relay_repeat_dropped", "relay_command_not_carried",
                  "relay_hook_failed", "relay_send_failed", "relay_reminder_sent"):
        assert f"event={event}" in said
    assert "reason=other" in said
    assert not any(w in said for w in (SECRET, "acme", "cli ", "Cli", "Sable", "two"))
