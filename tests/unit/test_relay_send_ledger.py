"""Somebody of the team answers from their own phone: whose message it was, and whether the agent waits."""

import asyncio
import copy
import hashlib
import logging
import random
from types import SimpleNamespace

import pytest

from cogno_gateway.relay._log import digest_of, word_of
from cogno_gateway.relay.send_ledger import (ClaimedLines, HoldState, LedgerFamilies, LedgerSettings,
                                             OWN_FROM_HOST, OWN_FROM_TEAM, OWN_UNCERTAIN, PauseState,
                                             RecordState, SendLedger, SendLedgerChannel, WrapState,
                                             agent_may_answer, classify_own, wrap_channel)
from cogno_gateway.types import SendResult
from tests.unit.relay_doubles import FakeChannel, FakeRedis

SETTINGS = LedgerSettings(sent_id_s=90, sending_s=30, pause_s=200, lines_s=500, lines_max=3, line_chars=10,
                          held_s=400, held_max=2, held_chars=12, retry_s=25)
WHERE = ("acme", "whatsapp", "Person-9")


def canonical(channel, conv):
    return conv.strip().lower()


def ledger_of(redis, **more):
    return SendLedger(redis, SETTINGS, canonical=canonical, clock=lambda: redis.now,
                      digest=lambda v: hashlib.sha256(v.encode()).hexdigest()[:8], **more)


@pytest.fixture
def redis():
    return FakeRedis()


@pytest.fixture
def ledger(redis):
    return ledger_of(redis)


def text(said="hello", **more):
    return SimpleNamespace(text=said, **more)


# ── whose message was it ─────────────────────────────────────────────────────────────────────────
def test_the_three_answers():
    assert classify_own(id_recorded=True, sending_active=True) == OWN_FROM_HOST
    assert classify_own(id_recorded=False, sending_active=True) == OWN_UNCERTAIN
    assert classify_own(id_recorded=False, sending_active=False) == OWN_FROM_TEAM


async def test_the_id_of_a_send_is_the_hosts_until_it_is_forgotten(redis, ledger):
    channel = SendLedgerChannel(FakeChannel("whatsapp", SendResult(ok=True, message_ids=["a", "b"])),
                                ledger=ledger, tenant_id="acme")
    await channel.send("PERSON-9", text())
    assert await ledger.classify(*WHERE, "a") == OWN_FROM_HOST
    assert await ledger.classify(*WHERE, "b") == OWN_FROM_HOST
    assert await ledger.classify(*WHERE, "c") == OWN_FROM_TEAM
    assert await ledger.classify(*WHERE, "") == OWN_FROM_TEAM
    assert await ledger.classify("other", "whatsapp", "Person-9", "a") == OWN_FROM_TEAM
    redis.now += 91
    assert await ledger.classify(*WHERE, "a") == OWN_FROM_TEAM


async def test_while_a_send_is_in_flight_nobody_can_tell(ledger):
    seen = []

    class Slow(FakeChannel):
        async def send(self, recipient, message):
            seen.append(await ledger.classify(*WHERE, "echo"))
            return await super().send(recipient, message)
    await SendLedgerChannel(Slow("whatsapp"), ledger=ledger, tenant_id="acme").send("person-9", text())
    assert seen == [OWN_UNCERTAIN]
    assert await ledger.classify(*WHERE, "echo") == OWN_FROM_TEAM


async def test_the_first_of_two_sends_to_end_does_not_clear_the_other(ledger):
    await ledger.send_started(*WHERE)
    await ledger.send_started(*WHERE)
    await ledger.send_named(*WHERE, ["a", ""])
    assert await ledger.classify(*WHERE, "echo") == OWN_UNCERTAIN
    await ledger.send_named(*WHERE, ["b"])
    assert await ledger.classify(*WHERE, "echo") == OWN_FROM_TEAM


@pytest.mark.parametrize("answer", [SendResult(ok=False, error="x"), SendResult(ok=True),
                                    SendResult(ok=False, message_ids=["a"]), RuntimeError("boom")],
                         ids=["refused", "no id", "refused with an id", "raised"])
async def test_a_send_with_no_id_leaves_a_doubt_that_ends(redis, ledger, answer):
    inner = FakeChannel("whatsapp", answer)
    channel = SendLedgerChannel(inner, ledger=ledger, tenant_id="acme")
    if isinstance(answer, Exception):
        with pytest.raises(RuntimeError):
            await channel.send("person-9", text())
    else:
        assert await channel.send("person-9", text()) is answer
    assert await ledger.classify(*WHERE, "a") == OWN_UNCERTAIN
    redis.now += 31
    assert await ledger.classify(*WHERE, "a") == OWN_FROM_TEAM


async def test_what_the_channel_raises_comes_out_by_its_class(ledger):
    channel = SendLedgerChannel(FakeChannel("whatsapp", KeyError("the secret words")), ledger=ledger,
                                tenant_id="acme")
    with pytest.raises(KeyError) as raised:
        await channel.send("person-9", text())
    assert "secret" not in str(raised.value) and raised.value.__context__ is None


@pytest.mark.parametrize("raises", [False, True], ids=["refused", "raised"])
async def test_the_doubt_counts_from_the_failure_and_not_from_the_start(redis, ledger, raises):
    class Slow(FakeChannel):
        async def send(self, recipient, message):
            redis.now += 25
            return await super().send(recipient, message)
    answer = RuntimeError("boom") if raises else SendResult(ok=False)
    channel = SendLedgerChannel(Slow("whatsapp", answer), ledger=ledger, tenant_id="acme")
    try:
        await channel.send("person-9", text())
    except RuntimeError:
        assert raises
    redis.now += 29
    assert await ledger.classify(*WHERE, "x") == OWN_UNCERTAIN
    redis.now += 2
    assert await ledger.classify(*WHERE, "x") == OWN_FROM_TEAM


async def test_ids_with_no_word_that_it_went_are_a_doubt(ledger):
    class Ids:
        message_ids = ["a"]
    await SendLedgerChannel(FakeChannel("whatsapp", Ids()), ledger=ledger, tenant_id="acme").send("person-9", text())
    assert await ledger.classify(*WHERE, "a") == OWN_UNCERTAIN


async def test_a_failed_send_is_out_of_the_count(redis, ledger):
    await ledger.send_started(*WHERE)
    await ledger.send_unnamed(*WHERE)
    redis.now += 20
    await ledger.send_started(*WHERE)
    await ledger.send_named(*WHERE, ["a"])
    redis.now += 11                                         # the mark of the failure is over
    assert await ledger.classify(*WHERE, "x") == OWN_FROM_TEAM


async def test_of_sends_that_overlap_none_is_ever_taken_for_the_teams(redis, ledger):
    """An echo that arrives at any moment of its send: before the answer, at the ending, after it."""
    chance, seen, ids = random.Random(11), [], iter(range(10 ** 6))

    async def pause(top):
        for _ in range(chance.randrange(top)):
            await asyncio.sleep(0)

    async def echo(mid):
        for _ in range(4):                                  # the provider says it again and again
            await pause(9)
            seen.append(await ledger.classify(*WHERE, mid))

    class Echoing(FakeChannel):
        async def send(self, recipient, message):
            mid = f"m{next(ids)}"
            echoes.append(asyncio.ensure_future(echo(mid)))
            await pause(12)
            return SendResult(ok=True, message_ids=[mid])

    async def one():
        await pause(15)
        await channel.send("person-9", text())
    echoes = []
    channel = SendLedgerChannel(Echoing("whatsapp"), ledger=ledger, tenant_id="acme")
    for _ in range(60):
        await asyncio.gather(*(one() for _ in range(3)))
    await asyncio.gather(*echoes)
    assert len(seen) == 60 * 3 * 4 and set(seen) == {OWN_FROM_HOST, OWN_UNCERTAIN}
    assert await ledger.classify(*WHERE, "somebody else's") == OWN_FROM_TEAM            # and the count is over
    assert ledger.sending_key(*WHERE) not in redis.values


async def test_a_send_that_was_not_counted_takes_nothing_from_the_one_that_was(redis, ledger):
    class Second(FakeChannel):
        async def send(self, recipient, message):
            if message.text == "first":
                redis.down = False                          # it began while the store was down
                await ledger.send_started(*WHERE)           # and another one begins
            return await super().send(recipient, message)
    for answer in (SendResult(ok=True, message_ids=["a"]), RuntimeError("boom"), SendResult(ok=False)):
        redis.down = True
        channel = SendLedgerChannel(Second("whatsapp", answer), ledger=ledger, tenant_id="acme")
        try:
            await channel.send("person-9", text("first"))
        except RuntimeError:
            pass
        redis.values.pop(ledger.failed_key(*WHERE), None)
        assert await ledger.classify(*WHERE, "echo of the other") == OWN_UNCERTAIN
        await ledger.send_named(*WHERE, ["b"])
        assert await ledger.classify(*WHERE, "x") == OWN_FROM_TEAM


async def test_an_end_with_no_start_does_not_hide_the_next_send(ledger):
    await ledger.send_named(*WHERE, ["a"])                  # the store was down when that send began
    await ledger.send_started(*WHERE)
    assert await ledger.classify(*WHERE, "x") == OWN_UNCERTAIN


async def test_a_mark_never_outlives_a_crash(redis, ledger):
    await ledger.send_started(*WHERE)                      # and the process dies
    redis.now += 31
    assert await ledger.classify(*WHERE, "x") == OWN_FROM_TEAM


async def test_a_reaction_leaves_no_mark(redis, ledger):
    inner = FakeChannel("whatsapp")
    await SendLedgerChannel(inner, ledger=ledger, tenant_id="acme").send("person-9", text(reaction="+"))
    assert len(inner.sent) == 1 and redis.calls == []


async def test_a_store_that_is_down_never_costs_a_send(redis, ledger):
    redis.down = True
    inner = FakeChannel("whatsapp")
    result = await SendLedgerChannel(inner, ledger=ledger, tenant_id="acme").send("person-9", text())
    assert result.ok and len(inner.sent) == 1
    assert await ledger.classify(*WHERE, "a") == OWN_UNCERTAIN


async def test_everything_else_is_the_wrapped_channels(ledger):
    inner = FakeChannel("whatsapp")
    inner.typing = "yes"
    channel = SendLedgerChannel(inner, ledger=ledger, tenant_id="acme")
    assert channel.typing == "yes" and channel.name == "whatsapp"
    with pytest.raises(AttributeError):
        channel.nothing
    assert copy.copy(channel).typing == "yes"
    with pytest.raises(ValueError):
        SendLedgerChannel(inner, ledger=ledger, tenant_id=" ")


# ── the pause ────────────────────────────────────────────────────────────────────────────────────
async def test_a_reply_of_the_team_pauses_the_agent_and_the_pause_ends(redis, ledger):
    assert await ledger.pause_state(*WHERE) is PauseState.CLEAR
    assert await ledger.record_team_message(*WHERE, line="I am on it", message_id="m1") is RecordState.NEW
    assert await ledger.record_team_message(*WHERE, line="I am on it", message_id="m1") is RecordState.REPEAT
    assert await ledger.pause_state("acme", "WhatsApp", " person-9 ") is PauseState.PAUSED
    assert await ledger.pause_state("other", "whatsapp", "person-9") is PauseState.CLEAR
    redis.now += 201
    assert await ledger.pause_state(*WHERE) is PauseState.CLEAR


@pytest.mark.parametrize("left, lasts", [(50, 50), (0, 1), (-9, 1), (10 ** 9, 200), (50.9, 50), (None, 200)])
async def test_a_late_reply_pauses_for_what_is_left(redis, ledger, left, lasts):
    await ledger.record_team_message(*WHERE, line="x", message_id="m1", pause_s=left)
    redis.now += lasts - 0.5
    assert await ledger.pause_state(*WHERE) is PauseState.PAUSED
    redis.now += 1
    assert await ledger.pause_state(*WHERE) is PauseState.CLEAR


async def test_a_late_reply_never_shortens_the_pause(redis, ledger):
    await ledger.record_team_message(*WHERE, line="x", message_id="m1")
    await ledger.record_team_message(*WHERE, line="y", message_id="m2", pause_s=5)
    redis.now += 150
    assert await ledger.pause_state(*WHERE) is PauseState.PAUSED


async def test_the_lines_are_cut_counted_and_forgotten_one_by_one(redis, ledger):
    for n, line in enumerate(["first", "x" * 11, "a\tb\tc", ""]):
        await ledger.record_team_message(*WHERE, line=line, message_id=f"m\t{n}")
        redis.now += 100
    assert await ledger.team_lines(*WHERE) == ["x" * 9 + "…", "a\tb\tc", ""]
    redis.now += 201
    assert await ledger.team_lines(*WHERE) == ["a\tb\tc", ""]
    await ledger.record_team_message(*WHERE, line="x" * 10, message_id="whole")
    assert (await ledger.team_lines(*WHERE))[-1] == "x" * 10
    assert await ledger.team_lines("other", "whatsapp", "person-9") == []


def test_what_an_unknown_state_decides():
    assert all(agent_may_answer(state, when_unknown=said)
               for state in (PauseState.CLEAR, HoldState.CLEAR) for said in (True, False))
    for state in (PauseState.PAUSED, HoldState.HELD):
        assert not any(agent_may_answer(state, when_unknown=said) for said in (True, False))
    for state in (PauseState.UNKNOWN, HoldState.UNKNOWN):
        assert agent_may_answer(state, when_unknown=False) is False
        assert agent_may_answer(state, when_unknown=True) is True


def test_what_a_store_that_is_down_means_has_to_be_said():
    for state in (*PauseState, *HoldState):
        with pytest.raises(TypeError):
            agent_may_answer(state)
        for word in (1, 0, None, "", "false"):
            with pytest.raises(TypeError):
                agent_may_answer(state, when_unknown=word)


def test_a_state_is_neither_yes_nor_no():
    for state in (*PauseState, *HoldState, *RecordState, *WrapState):
        with pytest.raises(TypeError):
            bool(state)


# ── held, and taken back once ────────────────────────────────────────────────────────────────────
async def test_a_message_is_held_only_under_a_pause(redis, ledger):
    assert await ledger.hold(*WHERE, line="hi", now=redis.now) is HoldState.CLEAR
    assert await ledger.due_conversations("acme", "whatsapp", now=redis.now + 9) == []
    await ledger.record_team_message(*WHERE, line="x", message_id="m1")
    for line in ("one", "two", "y" * 20):
        assert await ledger.hold(*WHERE, line=line, now=redis.now) is HoldState.HELD
    assert await ledger.claim(*WHERE, now=redis.now) == ClaimedLines(True)
    assert await ledger.due_conversations("acme", "whatsapp", now=redis.now + 24) == []
    assert await ledger.due_conversations("acme", "whatsapp", now=redis.now + 25) == ["person-9"]
    redis.now += 201
    taken = await ledger.claim(*WHERE, now=redis.now)
    assert taken.known and taken.lines == ("two", "y" * 12)
    assert "two" not in repr(taken)
    assert await ledger.due_conversations("acme", "whatsapp", now=redis.now + 999) == []


async def test_two_sweeps_never_take_the_same_line(redis, ledger):
    await ledger.record_team_message(*WHERE, line="x", message_id="m1")
    await ledger.hold(*WHERE, line="hi", now=redis.now)
    redis.now += 201
    got = await asyncio.gather(*(ledger.claim(*WHERE, now=redis.now) for _ in range(3)))
    assert sorted(len(g.lines) for g in got) == [0, 0, 1] and all(g.known for g in got)


async def test_only_the_literal_true_takes_the_lines_under_a_live_pause(redis, ledger):
    await ledger.record_team_message(*WHERE, line="x", message_id="m1")
    await ledger.hold(*WHERE, line="hi", now=redis.now)
    assert (await ledger.claim(*WHERE, now=redis.now, ignore_pause=1)).lines == ()
    assert (await ledger.claim(*WHERE, now=redis.now, ignore_pause=True)).lines == ("hi",)


async def test_what_the_team_answered_is_not_answered_again(redis, ledger):
    await ledger.record_team_message(*WHERE, line="x", message_id="m1")
    await ledger.hold(*WHERE, line="hi", now=redis.now)
    assert await ledger.drop_held(*WHERE) is True
    assert await ledger.due_conversations("acme", "whatsapp", now=redis.now + 999) == []
    redis.now += 201
    assert (await ledger.claim(*WHERE, now=redis.now)).lines == ()
    assert await ledger.due_conversations("acme", "whatsapp", now=redis.now + 999) == []


async def test_only_what_is_still_due_is_put_off(redis, ledger):
    """The team goes on talking past the life of what was held. A sweep that comes then puts nothing off: the
    index it would write has no end, and a conversation with nothing held would stay due for good."""
    async def paused():
        await ledger.record_team_message(*WHERE, line="x", message_id="m1")
    await paused()
    await ledger.hold(*WHERE, line="hi", now=redis.now)
    assert await ledger.claim(*WHERE, now=redis.now) == ClaimedLines(True)
    assert await ledger.due_conversations("acme", "whatsapp", now=redis.now + 25) == ["person-9"]
    await ledger.hold("acme", "whatsapp", "person-7", line="hi", now=redis.now)
    await ledger.drop_held(*WHERE)                                        # answered: the index lives, for others
    assert await ledger.claim(*WHERE, now=redis.now) == ClaimedLines(True)
    assert await ledger.due_conversations("acme", "whatsapp", now=redis.now + 999) == []
    await ledger.hold(*WHERE, line="again", now=redis.now)
    redis.now += SETTINGS.held_s
    await paused()
    assert await ledger.claim(*WHERE, now=redis.now) == ClaimedLines(True)
    assert await ledger.due_conversations("acme", "whatsapp", now=redis.now + 999) == []
    assert ledger.due_key("acme", "whatsapp") not in redis.values and set(redis.values) == set(redis.ends)


@pytest.mark.parametrize("sooner", range(4))
async def test_what_is_written_while_the_rest_is_forgotten_is_forgotten_or_due(redis, ledger, sooner):
    await ledger.record_team_message(*WHERE, line="x", message_id="m1")
    await ledger.hold(*WHERE, line="hi", now=redis.now)

    async def contact():
        for _ in range(sooner):
            await asyncio.sleep(0)
        await ledger.hold(*WHERE, line="and also", now=redis.now)
    dropped, _ = await asyncio.gather(ledger.drop_held(*WHERE), contact())
    assert dropped is True
    kept = redis.values.get(ledger.held_key(*WHERE)) or []
    due = await ledger.due_conversations("acme", "whatsapp", now=redis.now)
    assert (kept, due) in ((["and also"], ["person-9"]), ([], []))
    redis.now += 201
    assert (await ledger.claim(*WHERE, now=redis.now)).lines == tuple(kept)


async def test_every_step_is_one_call_to_the_store(redis, ledger):
    """Between two calls somebody else writes, so what belongs together is one of them."""
    for call in (lambda: ledger.classify(*WHERE, "a"), lambda: ledger.send_started(*WHERE),
                 lambda: ledger.send_named(*WHERE, ["a", "b"]), lambda: ledger.send_unnamed(*WHERE),
                 lambda: ledger.record_team_message(*WHERE, line="x"), lambda: ledger.team_lines(*WHERE),
                 lambda: ledger.pause_state(*WHERE), lambda: ledger.hold(*WHERE, line="x", now=1.0),
                 lambda: ledger.claim(*WHERE, now=1.0), lambda: ledger.drop_held(*WHERE),
                 lambda: ledger.due_conversations("acme", "whatsapp", now=1.0)):
        redis.calls.clear()
        await call()
        assert len(redis.calls) == 1


async def test_a_store_that_is_down_says_so_every_time(redis, ledger, caplog):
    redis.down = True
    with caplog.at_level(logging.DEBUG):
        assert await ledger.pause_state(*WHERE) is PauseState.UNKNOWN
        assert await ledger.hold(*WHERE, line="secret words", now=1.0) is HoldState.UNKNOWN
        assert await ledger.record_team_message(*WHERE, line="secret words") is RecordState.UNKNOWN
        assert await ledger.claim(*WHERE, now=1.0) == ClaimedLines(False)
        assert await ledger.team_lines(*WHERE) is None
        assert await ledger.due_conversations("acme", "whatsapp", now=1.0) is None
        assert await ledger.drop_held(*WHERE) is False
        assert await ledger.send_started(*WHERE) is False
        assert await ledger.send_named(*WHERE, ["a"]) is False
        assert await ledger.send_unnamed(*WHERE) is False
        assert await ledger.classify(*WHERE, "a") == OWN_UNCERTAIN
    lines = [r.getMessage() for r in caplog.records]
    assert len(lines) == 11 and all("event=ledger_store_failed" in m and "error=StoreDown" in m for m in lines)
    said = " ".join(lines).lower()
    assert not any(w in said for w in ("acme", "person-9", "secret", "redis://"))


def test_a_word_of_a_log_line_is_one_word_of_a_code():
    assert [word_of(v) for v in ("WhatsApp_evo ", "", None, "two words", "+1 555", "q@example.com", "x" * 41)
            ] == ["whatsapp_evo", "-", "-", "other", "other", "other", "other"]
    assert digest_of(lambda v: "abc", "") == "-"


async def test_no_digest_and_a_broken_one_say_nothing(redis, caplog):
    redis.down = True

    def broken(value):
        raise RuntimeError(value)
    for digest in (None, broken, lambda v: ""):
        caplog.clear()
        found = SendLedger(redis, SETTINGS, canonical=canonical, digest=digest)
        assert await found.pause_state(*WHERE) is PauseState.UNKNOWN
        assert "tenant_sha=- " in caplog.records[0].getMessage()


# ── the keys ─────────────────────────────────────────────────────────────────────────────────────
def test_every_key_of_a_company_is_under_its_own_name(ledger):
    keys = [ledger.sent_id_key("acme", "WhatsApp", "m1"), ledger.sending_key(*WHERE), ledger.failed_key(*WHERE),
            ledger.pause_key(*WHERE), ledger.lines_key(*WHERE), ledger.held_key(*WHERE),
            ledger.due_key("acme", "whatsapp")]
    assert len(set(keys)) == 7
    ids = [ledger.sent_id_key("acme", "whatsapp", "i" * 512 + end) for end in ("a", "b")]
    assert ids[0] == ids[1] != ledger.sent_id_key("acme", "whatsapp", "i" * 511)
    assert all(k.split(":")[1:3] == ["acme", "whatsapp"] for k in keys)
    assert {k.split(":")[0] for k in keys} == {"relay_sent", "relay_pause", "relay_lines", "relay_held",
                                               "relay_due"}


async def test_a_key_that_two_conversations_would_share_is_refused(ledger):
    for tenant, channel, conv in (("", "whatsapp", "p"), ("  ", "whatsapp", "p"), (None, "whatsapp", "p"),
                                  ("a:b", "whatsapp", "p"), ("acme", "", "p"), ("acme", "x:y", "p"),
                                  ("acme", "whatsapp", ""), ("acme", "whatsapp", "  ")):
        for call in (ledger.pause_state(tenant, channel, conv),
                     ledger.record_team_message(tenant, channel, conv, line="x"),
                     ledger.hold(tenant, channel, conv, line="x", now=1.0),
                     ledger.claim(tenant, channel, conv, now=1.0),
                     ledger.classify(tenant, channel, conv, "m")):
            with pytest.raises(ValueError):
                await call


async def test_a_sender_with_no_canonical_form_has_no_key(redis):
    for found in (None, "", "  "):
        ledger = SendLedger(redis, SETTINGS, canonical=lambda channel, conv, found=found: found)
        with pytest.raises(ValueError):
            await ledger.pause_state(*WHERE)


async def test_a_moment_is_a_finite_number(ledger):
    for now in (float("nan"), float("inf"), True, "1", None):
        with pytest.raises(ValueError):
            await ledger.hold(*WHERE, line="x", now=now)
        with pytest.raises(ValueError):
            await ledger.claim(*WHERE, now=now)
        with pytest.raises(ValueError):
            await ledger.due_conversations("acme", "whatsapp", now=now)
    with pytest.raises(ValueError):
        await ledger.record_team_message(*WHERE, line="x", pause_s=float("nan"))


def test_the_settings_and_the_families_are_checked():
    good = {f: getattr(SETTINGS, f) for f in SETTINGS.__dataclass_fields__}
    for value in (1, 10 ** 9):
        assert LedgerSettings(**{name: value for name in good}).held_max == value
    for name in good:
        for bad in (0, -1, True, 1.5, float("inf"), "9", None, 10 ** 9 + 1):
            with pytest.raises(ValueError):
                LedgerSettings(**{**good, name: bad})
    for bad in (dict(sent=""), dict(sent=None), dict(sent="A"), dict(sent="a:b"), dict(sent="relay_due"), dict(held="x" * 33)):
        with pytest.raises(ValueError):
            LedgerFamilies(**bad)


async def test_two_families_never_meet(redis):
    one = ledger_of(redis)
    two = ledger_of(redis, families=LedgerFamilies("sent2", "pause2", "lines2", "held2", "due2"))
    await one.record_team_message(*WHERE, line="x")
    assert await one.pause_state(*WHERE) is PauseState.PAUSED
    assert await two.pause_state(*WHERE) is PauseState.CLEAR


# ── which channels are wrapped ───────────────────────────────────────────────────────────────────
def test_only_an_armed_company_on_an_echoing_channel_is_recorded(redis, ledger, caplog):
    def wrap(name="whatsapp", armed=True, found=ledger):
        inner = FakeChannel(name)
        done = wrap_channel(inner, ledger=found, tenant_id="acme", armed=armed,
                            echoes=lambda n: n == "whatsapp")
        return done.state, done.channel is inner
    assert wrap() == (WrapState.RECORDING, False)
    assert wrap(armed=False) == (WrapState.OFF, True)
    assert wrap(armed=1) == (WrapState.OFF, True)
    assert wrap("telegram") == (WrapState.OFF, True)
    assert not caplog.records
    assert wrap(found=None) == (WrapState.NO_STORE, True)
    assert "event=ledger_not_recording reason=no_store" in caplog.text
    assert redis.calls == []
