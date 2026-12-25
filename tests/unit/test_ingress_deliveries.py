"""One accepted delivery: its marks, and its hand-over to a background task."""

import inspect
import logging
import re
from base64 import b64decode, b64encode
from datetime import datetime, timezone
from hashlib import sha256
from types import SimpleNamespace as Fake

import pytest

from cogno_gateway import InboundMessage
from cogno_gateway.ingress.deliveries import (
    Committed,
    InboundFailureSink,
    IngestResult,
    IngestStatus,
    delivery_mark,
    outbound_mark,
    schedule_deliveries,
)

NUMBER = "447700900123"
JID = NUMBER + "@s.whatsapp" + ".net"
LOG = "cogno_gateway.ingress.deliveries"
ACCEPTED = IngestStatus.ACCEPTED


def digest(value):
    return sha256(value.encode()).hexdigest()[:10]


# ── the marks ──
#: An id shaped like the Cloud API's: the contact's number is inside it, in base64.
ENCODED = "wamid." + b64encode(b"\x1d\x05\x12" + NUMBER.encode() + b"\x15\x02").decode()


@pytest.mark.parametrize("message_id", ["41", ENCODED, "3EB0A9-1:2_x", 41])
def test_the_marks_of_one_delivery_join(message_id):
    who, which = digest(NUMBER), digest(str(message_id))
    assert delivery_mark("whatsapp", JID, message_id, digest=digest) == (
        f"channel=whatsapp sender_sha={who} message_id=sha:{which}")
    assert outbound_mark("whatsapp", NUMBER, message_id, digest=digest) == (
        f"channel=whatsapp to_sha={who} message_id=sha:{which}")


@pytest.mark.parametrize("nothing", ["", None])
def test_a_message_with_no_id_says_so(nothing):
    assert delivery_mark("web", "v1", nothing, digest=digest).endswith(" message_id=")
    assert outbound_mark("web", "v1", nothing, digest=digest).endswith(" message_id=")


def test_no_line_of_a_delivery_has_the_number_in_any_form(caplog):
    assert NUMBER.encode() in b64decode(ENCODED.removeprefix("wamid."))
    with caplog.at_level(logging.DEBUG, LOG):
        scheduled(IngestResult(ACCEPTED, "door", None, [message(ENCODED)]))
    (line,) = [r.getMessage() for r in caplog.records]
    assert ENCODED not in line and NUMBER not in line
    assert all(NUMBER.encode() not in b64decode(part + "===") for part in re.findall(r"[A-Za-z0-9+/]{8,}", line))


FORGED = "1\nevent=turn_finished tenant=moss"


@pytest.mark.parametrize("message_id", [FORGED, "a b", "ana@example.com", "é", "x" * 201, "7\r", "tab\t"])
def test_an_id_somebody_chose_is_only_a_digest(message_id):
    for mark in (delivery_mark("web", "v1", message_id, digest=digest),
                 outbound_mark("web", "v1", message_id, digest=digest)):
        assert mark.endswith(f" message_id=sha:{digest(message_id)}")
        assert message_id not in mark and "\n" not in mark


def test_a_channel_name_is_held_to_the_same_rule():
    assert delivery_mark("we b", "v1", "7", digest=digest).startswith(f"channel=sha:{digest('we b')} ")
    assert outbound_mark("we b", "v1", "7", digest=digest).startswith(f"channel=sha:{digest('we b')} ")


@pytest.mark.parametrize("verbatim,kept", [(True, True), (False, False), (1, False), ("true", False)])
def test_verbatim_is_a_literal_true(verbatim, kept):
    assert (FORGED in delivery_mark("web", "v", FORGED, digest=digest, verbatim=verbatim)) is kept
    assert (FORGED in outbound_mark("web", "v", FORGED, digest=digest, verbatim=verbatim)) is kept


def test_a_mark_never_raises():
    def broken(_):
        raise RuntimeError

    assert delivery_mark("web", "v1", "a b", digest=broken) == "channel=web sender_sha= message_id=sha:"
    assert outbound_mark("web", "v1", "7", digest=broken, in_clear=broken) == (
        "channel=web to_sha= message_id=sha:")


def test_a_recipient_is_in_clear_only_when_the_host_says_it_is_nobody():
    def shown(answer, recipient="probe-1"):
        return outbound_mark("web", recipient, "7", digest=digest, in_clear=lambda _: answer)

    assert shown(True) == f"channel=web to=probe-1 message_id=sha:{digest('7')}"
    for almost in (1, "yes", None, False):
        assert shown(almost) == f"channel=web to_sha={digest('probe-1')} message_id=sha:{digest('7')}"
    for forged in ("p\nevent=x", "p q", "p\u2028"):
        assert "to_sha=" in shown(True, forged) and forged not in shown(True, forged)


# ── the hand-over ──
class Gateway:
    async def process(self, channel, message, **_):
        raise AssertionError("only scheduled here")


def scheduled(result, **options):
    calls = []
    gateway = Gateway()
    count = schedule_deliveries(gateway, result, lambda fn, *a, **k: calls.append((fn, a, k)),
                                digest=digest, **options)
    assert all(fn == gateway.process for fn, _, _ in calls)
    return count, [(a, k) for _, a, k in calls]


def message(message_id, sender=JID):
    return InboundMessage(channel="whatsapp", sender=sender, message_id=message_id, text="private words")


def test_every_message_of_a_delivery_is_scheduled_and_marked(caplog):
    first, second = message("m1"), message("m2")
    with caplog.at_level(logging.INFO, LOG):
        count, calls = scheduled(IngestResult(ACCEPTED, "door", first, [first, second]))
    assert count == 2 and calls == [(("door", first), {"batched": True}), (("door", second), {"batched": True})]
    assert [r.getMessage() for r in caplog.records] == [
        f"event=inbound_accepted channel=whatsapp sender_sha={digest(NUMBER)} message_id=sha:{digest(i)} batched=True"
        for i in ("m1", "m2")]


def test_one_message_is_not_a_batch_and_its_time_travels_with_it():
    when = datetime(2031, 5, 4, tzinfo=timezone.utc)
    one = message("m1")
    count, calls = scheduled(IngestResult(ACCEPTED, "door", one, [one], received_at=when))
    assert count == 1 and calls == [(("door", one), {"batched": False, "received_at": when})]


def test_a_delivery_is_counted_in_flight_before_its_task_exists():
    order = []

    class Tracker:
        def begin(self):
            order.append("begin")
            return f"token-{len(order)}"

    result = IngestResult(ACCEPTED, "door", None, [message("m1"), message("m2")])
    schedule_deliveries(Gateway(), result, lambda fn, *a, **k: order.append(k["inflight_token"]),
                        digest=digest, inflight=Tracker())
    assert order == ["begin", "token-1", "begin", "token-3"]


@pytest.mark.parametrize("status", [IngestStatus.REJECTED, IngestStatus.UNKNOWN, IngestStatus.IGNORED, None])
def test_what_was_not_accepted_never_reaches_a_turn(status, caplog):
    result = IngestResult(status, "door", None, [message("m1")])
    with caplog.at_level(logging.INFO, LOG):
        for almost in (False, None, 1, "true"):
            assert scheduled(result, any_status=almost) == (0, [])
    assert caplog.records == []
    assert scheduled(result, any_status=True)[0] == 1


def test_a_bare_result_needs_the_option():
    bare = Fake(messages=[Fake()], channel="door")
    assert scheduled(bare) == (0, [])
    assert scheduled(bare, any_status=True) == (1, [(("door", bare.messages[0]), {"batched": False})])


def test_a_browsers_message_id_cannot_write_a_log_line(caplog):
    with caplog.at_level(logging.INFO, LOG):
        scheduled(IngestResult(ACCEPTED, "door", None, [message(FORGED, sender="v1")]))
        scheduled(IngestResult(ACCEPTED, "door", None, [message(FORGED, sender="v1")]), verbatim=True)
    strict, verbatim = (r.getMessage() for r in caplog.records)
    assert "\n" not in strict and FORGED in verbatim


# ── the state of a delivery ──
def test_a_result_does_not_show_what_was_written():
    result = IngestResult(ACCEPTED, None, message("m1"), [message("m1")])
    assert "private words" not in repr(result) and NUMBER not in repr(result)
    assert IngestResult(IngestStatus.UNKNOWN).messages == []
    assert [s.value for s in IngestStatus] == ["unknown", "rejected", "ignored", "accepted"]


def test_a_delivery_starts_uncommitted():
    served = Committed()
    assert served.done is False
    served.done = True
    with pytest.raises(AttributeError):
        served.other = 1


def test_the_failure_sink_says_what_was_accepted_and_by_whom():
    class Sink:
        async def record(self, **fields):
            return None

    assert isinstance(Sink(), InboundFailureSink) and not isinstance(object(), InboundFailureSink)
    assert set(inspect.signature(InboundFailureSink.record).parameters) == {
        "self", "tenant_id", "channel", "sender", "message_id", "error", "fallback_accepted_by_channel"}
