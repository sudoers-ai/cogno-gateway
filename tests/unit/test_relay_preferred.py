"""One person on several channels: which one a message goes to, and never on two."""

from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest

from cogno_gateway.relay.delivery import DeliveryState, SendOutcome
from cogno_gateway.relay.preferred import ChannelInDoubt, PeopleRules, PreferredChannel, Route
from cogno_gateway.types import SendResult
from tests.unit.relay_doubles import FakeChannel, FakeRegistry, registered

REFUSED, LOST = SendResult(ok=False, error="403"), httpx.ReadTimeout("x")


def contact(user_id, channel, *, person="p1", preferred=False, role="client", active=True):
    return SimpleNamespace(user_id=user_id, label="Quill", channel=channel, person=person,
                           preferred=preferred, role=role, active=active)


class People:
    def __init__(self, *rows, broken=False, on=True):
        self.rows, self.broken, self.reads = rows, broken, 0
        self.rules = PeopleRules(
            enabled=lambda: on, link_id=lambda r: r.person,
            members=lambda rows, row: [r for r in rows if r.person and r.person == row.person],
            linked=self._linked, preferred=lambda rows: next((r for r in rows if r.preferred), None),
            same_role=lambda a, b: a.role == b.role, active=lambda r: r.active,
            receives=lambda r: r.channel != "Web", provider=lambda r: r.channel.lower(),
            family=lambda p: p.lower().split("_")[0], channel_name=lambda r: r.channel,
            names=lambda written: frozenset(w.strip(" ()").lower() for w in written.split("(")[1:]))
        self.rule = PreferredChannel(self.rules, digest=lambda v: "sha")

    async def _linked(self, directory, tenant_id, row):
        self.reads += 1
        if self.broken:
            raise RuntimeError("secret words")
        return [r for r in self.rows if r.person == row.person and r is not row]


def everywhere(tenant_id, row):
    return True


WA = contact("w", "WhatsApp")
TG = contact("t", "Telegram", preferred=True)


# ── which contact ────────────────────────────────────────────────────────────────────────────────
async def test_a_message_goes_to_the_channel_the_person_prefers():
    people = People(WA, TG)
    way = await people.rule.route(None, everywhere, "acme", WA)
    assert way.row is TG and way.channel == "Telegram" and way.doubt == ""
    assert way.name == "Quill (Telegram)" and "Quill" not in repr(way)
    way = await people.rule.route(None, everywhere, "acme", TG)
    assert way.row is TG and way.channel == "Telegram"
    way = await people.rule.route(None, everywhere, "acme", WA, sender_id="somebody else")
    assert way.row is TG


@pytest.mark.parametrize("why, people, reaches, more", [
    ("linking is off", People(WA, TG, on=False), everywhere, {}),
    ("no way to know the channels", People(WA, TG), None, {}),
    ("the channel was written", People(WA, TG), everywhere, dict(written="Quill (WhatsApp)")),
    ("the preferred one is the sender", People(WA, TG), everywhere, dict(sender_id="t")),
    ("the company has no such channel", People(WA, TG), lambda t, r: r is not TG, {}),
    ("another role", People(WA, contact("t", "Telegram", preferred=True, role="staff")),
     everywhere, {}),
    ("not active", People(WA, contact("t", "Telegram", preferred=True, active=False)), everywhere, {}),
    ("nobody is preferred", People(WA, contact("t", "Telegram")), everywhere, {}),
    ("nobody is linked", People(WA), everywhere, {}),
    ("the directory is down", People(WA, TG, broken=True), everywhere, {})], ids=lambda v: v
    if isinstance(v, str) else "")
async def test_anything_else_is_the_contact_it_was_addressed_to(why, people, reaches, more, caplog):
    way = await people.rule.route(None, reaches, "acme", WA, **more)
    assert way.row is WA and way.channel == "" and way.name == "Quill"
    assert ("event=preferred_channel_read_failed tenant_sha=sha error=RuntimeError" in caplog.text) is (
        people.broken)
    assert "secret words" not in caplog.text


async def test_a_contact_that_is_not_linked_costs_no_read():
    alone = contact("w", "WhatsApp", person="")
    people = People(alone, TG)
    assert (await people.rule.route(None, everywhere, "acme", alone)).row is alone
    assert (await people.rule.route(None, everywhere, "acme", None)).row is None
    assert people.reads == 0


def test_the_channel_has_to_be_the_contacts_own():
    rule = People().rule
    chat, phone = FakeChannel("telegram"), FakeChannel("whatsapp")
    both = FakeRegistry(registered(chat), registered(phone, provider="whatsapp"))
    assert rule.reached_by(both, "acme", WA) and rule.reached_by(both, "acme", TG)
    only = SimpleNamespace(for_provider=lambda t, p: registered(chat))         # answers its only channel
    assert rule.reached_by(only, "acme", TG) is True and rule.reached_by(only, "acme", WA) is False
    nameless = SimpleNamespace(for_provider=lambda t, p: SimpleNamespace(provider="", channel=phone))
    assert rule.reached_by(nameless, "acme", WA) is True
    assert rule.reached_by(FakeRegistry(), "acme", WA) is False
    assert rule.reached_by(None, "acme", WA) is False and rule.reached_by(both, "", WA) is False
    assert rule.reached_by(only, "acme", contact("x", "")) is False
    renamed = SimpleNamespace(for_provider=lambda t, p: SimpleNamespace(provider="whatsapp", channel=chat))
    assert rule.reached_by(renamed, "acme", WA) is True and rule.reached_by(renamed, "acme", TG) is False
    anonymous = SimpleNamespace(provider=None, channel=SimpleNamespace(name=None))
    unknown = PreferredChannel(replace(rule.people, provider=lambda r: None))
    assert unknown.reached_by(SimpleNamespace(for_provider=lambda t, p: anonymous), "acme", WA) is False
    assert rule.usable(TG, WA, "acme", None) is False and rule.usable(TG, WA, "acme", everywhere) is True
    web = SimpleNamespace(for_provider=lambda t, p: registered(FakeChannel("web")))
    assert rule.reached_by(web, "acme", contact("x", "Web")) is False


def test_a_label_keeps_the_channel_that_was_written():
    rule = People(WA, TG).rule
    assert rule.written_label(WA, "Quill (whatsapp)") == "Quill (WhatsApp)"
    assert rule.written_label(WA, "Quill (telegram)") == "Quill"
    assert People(on=False).rule.written_label(WA, "Quill (whatsapp)") == "Quill"
    assert rule.written_label(contact("w", "WhatsApp", person=""), "Quill (whatsapp)") == "Quill"


def test_one_name_on_two_channels_is_one_person_only_when_all_of_them_are():
    rule = People().rule
    assert rule.same_person([WA, TG], "acme", everywhere) is TG
    stranger = contact("z", "Telegram", person="p2")
    staff = contact("s", "Telegram", role="staff")
    for near, reaches in (([WA, TG, stranger], everywhere), ([WA, TG, staff], everywhere), ([TG], everywhere),
                          ([], everywhere), ([WA, TG], None), ([WA, TG], lambda t, r: False),
                          ([WA, contact("t", "Telegram")], everywhere),
                          ([WA, contact("t", "Telegram", preferred=True, active=False)], everywhere)):
        assert rule.same_person(near, "acme", reaches) is None
    assert People(on=False).rule.same_person([WA, TG], "acme", everywhere) is None


def test_a_long_name_stays_on_one_line():
    row = replace(Route(contact("t", "Telegram"), "Telegram"))
    row.row.label = "A\nB " + "x" * 300
    assert row.name.startswith("A B xx") and "\n" not in row.name and row.name.endswith("x… (Telegram)")
    assert len(row.name) == 120 + len(" (Telegram)")
    row.row.label = "x" * 120
    assert row.name == "x" * 120 + " (Telegram)"
    row.row.label = None
    assert row.name == " (Telegram)" and Route(row.row).name == ""


# ── the send ─────────────────────────────────────────────────────────────────────────────────────
class Sender:
    """One attempt per contact: a delivery, a channel's answer, or silence."""

    def __init__(self, **answers):
        self.answers, self.tried, self.reports = answers, [], []

    async def __call__(self, row, report):
        self.tried.append(row.user_id)
        self.reports.append(report is not None)
        answer = self.answers.get(row.user_id, True)
        if answer is True or isinstance(answer, (SendOutcome, DeliveryState)):
            return answer
        if answer is not None and report is not None:
            report.append(answer)
        return False


async def send(sender, way=None, origin=WA, **more):
    return await People(WA, TG).rule.send_by(way or Route(TG, "Telegram"), origin, sender, **more)


async def test_the_preferred_channel_takes_it_and_the_other_never_hears_of_it():
    sender = Sender()
    way, done = await send(sender)
    assert (way.row, way.doubt, done, sender.tried) == (TG, "", True, ["t"])


async def test_a_certain_refusal_goes_to_the_other(caplog):
    sender = Sender(t=REFUSED)
    way, done = await send(sender)
    assert (way.row, way.channel, way.doubt, done, sender.tried) == (WA, "WhatsApp", "", True, ["t", "w"])
    assert "event=preferred_channel_down" in caplog.text
    way, done = await send(Sender(t=REFUSED, w=REFUSED))
    assert (way.row, way.doubt, done) == (WA, "", False)
    way, done = await send(Sender(t=REFUSED, w=LOST))
    assert (way.row, way.doubt, done) == (WA, "WhatsApp", False)


@pytest.mark.parametrize("answer", [LOST, None, SendResult(ok=False, error="new"),
                                    SendOutcome(DeliveryState.UNKNOWN), DeliveryState.UNKNOWN], ids=str)
async def test_a_doubt_is_the_end_of_it(answer):
    sender = Sender(t=answer)
    way, done = await send(sender)
    assert (way.row, way.doubt, sender.tried) == (TG, "Telegram", ["t"]) and not done


async def test_an_attempt_that_answers_a_state_is_read_by_it():
    sender = Sender(t=SendOutcome(DeliveryState.NOT_SENT))
    assert (await send(sender))[0].row is WA and sender.tried == ["t", "w"]
    sender = Sender(t=SendOutcome(DeliveryState.REHEARSED))
    way, done = await send(sender)
    assert (way.row, way.doubt, sender.tried) == (TG, "", ["t"])            # a rehearsal is no failure


@pytest.mark.parametrize("answer, tried, doubt, sent", [
    (SendResult(ok=False, error="403 HTTPStatusError"), ["t", "w"], "", False),
    (SendResult(ok=False, error="ReadTimeout"), ["t"], "Telegram", False),
    (SendResult(ok=False), ["t"], "Telegram", False), (SendResult(ok=True, message_ids=["1"]), ["t"], "", True),
    ("id-1", ["t"], "Telegram", True)], ids=["refused", "lost", "silent", "sent", "a text"])
async def test_a_result_that_says_not_ok_is_never_a_delivery(answer, tried, doubt, sent):
    asked = []

    async def attempt(row, report):                                         # hands the channel's own answer back
        asked.append(row.user_id)
        return answer
    rule = People(WA, TG).rule
    for more in ({}, dict(ok=bool)):
        if isinstance(answer, str) and more:
            doubt = ""                                                      # the host's word, for what is no answer
        asked.clear()
        way, done = await rule.send_by(Route(TG, "Telegram"), WA, attempt, **more)
        assert (asked, way.doubt, done) == (tried, doubt, answer)
        way, _ = await rule.send_by(Route(TG, "Telegram"), WA, attempt, held="Telegram", **more)
        assert (way.doubt == "") is (sent and not doubt)


async def test_the_option_that_sends_again_is_literal():
    for flag, tried in ((1, ["t"]), (True, ["t", "w"])):
        sender = Sender(t=None)
        await send(sender, silence_is_refusal=flag)
        assert sender.tried == tried


async def test_the_only_contact_names_its_doubt_too():
    sender = Sender(w=LOST)
    way, done = await send(sender, Route(WA))
    assert (way.row, way.channel, way.doubt, done, sender.tried) == (WA, "", "WhatsApp", False, ["w"])
    sender = Sender(w=REFUSED)
    assert (await send(sender, Route(WA)))[0].doubt == "" and sender.tried == ["w"]
    sender = Sender(w=LOST)
    way, done = await send(sender, Route(WA), only_contact_reports=False)
    assert (way.doubt, done, sender.reports) == ("", False, [False])
    sender = Sender()
    assert (await send(sender, Route(WA), only_contact_reports=0))[1] is True and sender.reports == [True]


async def test_a_channel_in_doubt_is_the_only_one_tried_again():
    sender = Sender(t=REFUSED)
    way, done = await send(sender, held="Telegram")
    assert (way.row, way.doubt, done, sender.tried) == (TG, "Telegram", False, ["t"])   # still in doubt
    sender = Sender()
    way, done = await send(sender, held="WhatsApp")
    assert (way.row, way.doubt, done, sender.tried) == (WA, "", True, ["w"])
    sender = Sender()
    way, done = await send(sender, Route(WA), held="Telegram")              # the preference changed meanwhile
    assert (way.row, way.doubt, done, sender.tried) == (TG, "", True, ["t"])
    sender = Sender()
    await send(sender, held="WhatsApp", only_contact_reports=False)
    await send(sender, held="WhatsApp")
    await send(sender, held="Telegram", only_contact_reports=False)
    assert sender.reports == [False, True, True]


@pytest.mark.parametrize("gone", [contact("t", "Telegram", role="staff"), contact("t", "Telegram", active=False),
                                  contact("t", "Telegram", person="p2")], ids=["role", "inactive", "unlinked"])
async def test_a_channel_that_is_no_longer_the_persons_sends_nothing(gone):
    sender = Sender()
    with pytest.raises(ChannelInDoubt) as refused:
        await People(WA, gone).rule.send_by(Route(WA), WA, sender, held="Telegram")
    assert sender.tried == [] and "Telegram" not in str(refused.value) and "Quill" not in str(refused.value)
