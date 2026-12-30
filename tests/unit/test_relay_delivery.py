"""What a send became: four answers, and a doubt is never one of the other three."""

import httpx
import pytest

from cogno_gateway.credential import CredentialError
from cogno_gateway.net import FAMILIES_EXHAUSTED
from cogno_gateway.relay.delivery import (DeliveryState, SendOutcome, may_have_arrived, state_of,
                                          state_of_failure)
from cogno_gateway.types import ANIMATION_UNSUPPORTED, SendResult

S = DeliveryState


def refused(text):
    return SendResult(ok=False, error=text)


def test_only_a_sent_message_is_true():
    assert [bool(s) for s in (S.SENT, S.REHEARSED, S.NOT_SENT, S.UNKNOWN)] == [True, False, False, False]
    assert [bool(SendOutcome(s)) for s in S] == [True, False, False, False]


def test_an_outcome_says_what_may_be_done_next():
    assert [SendOutcome(s).may_retry for s in (S.SENT, S.REHEARSED, S.NOT_SENT, S.UNKNOWN)] == [
        False, False, True, False]
    assert [SendOutcome(s).accepted() for s in (S.SENT, S.REHEARSED, S.UNKNOWN)] == [True, False, False]
    assert [SendOutcome(s).accepted(rehearsed_counts=True)
            for s in (S.SENT, S.REHEARSED, S.NOT_SENT, S.UNKNOWN)] == [True, True, False, False]
    assert SendOutcome(S.REHEARSED).accepted(rehearsed_counts=1) is False      # the literal, or nothing
    with pytest.raises(ValueError):
        SendOutcome("sent and gone")


def test_the_answer_of_a_channel_never_shows_in_the_repr():
    outcome = SendOutcome(S.NOT_SENT, "refused", True, RuntimeError("https://example.com/secret-path"))
    assert "secret-path" not in repr(outcome)


CERTAIN = [refused("400"), refused("404 Client Error"), refused("429 HTTPStatusError"), refused("502 X"),
           refused("503"), refused("Client error '403 Forbidden' for url"), refused("ConnectError"),
           refused("ConnectTimeout"), refused("PoolTimeout"), refused("All connection attempts failed"),
           refused("[Errno 111] Connection refused"), refused(FAMILIES_EXHAUSTED),
           refused("poll_unsupported"), refused(ANIMATION_UNSUPPORTED),
           httpx.ConnectError("x"), httpx.ConnectTimeout("x"), httpx.PoolTimeout("x")]
DOUBT = [refused(""), refused("   "), refused("ReadTimeout"), refused("WriteTimeout"), refused("ReadError"),
         refused("WriteError"), refused("RemoteProtocolError"), refused("The read operation timed out"),
         refused("Server disconnected without sending a response"), refused("500"), refused("504 X"),
         refused("Server error '500 Internal Server Error' for url"),
         SendResult(ok=False, error="400", message_ids=["first-part"]),
         httpx.ReadTimeout("x"), httpx.RemoteProtocolError("x"), TimeoutError("x"), ValueError("no json"),
         RuntimeError("500 inside")]


@pytest.mark.parametrize("answer", CERTAIN, ids=lambda a: f"{type(a).__name__} {getattr(a, 'error', '')}")
def test_a_refusal_certainly_did_not_arrive(answer):
    assert may_have_arrived(answer) is False
    assert state_of(answer) is S.NOT_SENT


@pytest.mark.parametrize("answer", DOUBT, ids=lambda a: f"{type(a).__name__} {getattr(a, 'error', '')}")
def test_a_lost_answer_is_a_doubt(answer):
    assert may_have_arrived(answer) is True
    assert state_of(answer) is S.UNKNOWN


def test_an_answer_nobody_listed_is_a_doubt_and_no_option_says_otherwise():
    for answer in (refused("something new"), refused("1500 credits"), RuntimeError("something new")):
        assert may_have_arrived(answer) is True and state_of(answer) is S.UNKNOWN
        for read in (may_have_arrived, state_of):
            with pytest.raises(TypeError):
                read(answer, unlisted_is_refused=True)


def test_a_text_that_says_both_is_a_doubt():
    assert state_of(refused("ReadTimeout, then connection refused")) is S.UNKNOWN
    assert state_of(refused("500 after ConnectError")) is S.UNKNOWN


@pytest.mark.parametrize("broken", [
    "CloseError", "peer closed connection without sending complete message body", "ConnectionResetError",
    "[Errno 104] Connection reset by peer", "BrokenPipeError", "[Errno 32] Broken pipe",
    "ConnectionAbortedError", "[Errno 103] Software caused connection abort"])
def test_a_connection_that_broke_is_a_doubt_whatever_else_the_text_says(broken):
    """A proxy answers 502 when the connection behind it broke after the request, and the message may be there."""
    for text in (broken, f"502 {broken}", f"503: {broken.upper()}", f"ConnectError, then {broken}",
                 f"Client error '400 Bad Request': {broken}"):
        assert may_have_arrived(refused(text)) is True and state_of(refused(text)) is S.UNKNOWN
    assert state_of(refused("502 the peer closed")) is S.NOT_SENT       # it says none of them


def test_an_answer_that_cannot_be_read_is_a_doubt():
    class Unreadable:
        @property
        def ok(self):
            raise RuntimeError("no")

    class NoText(RuntimeError):
        def __str__(self):
            raise RuntimeError("no")

    class Odd:
        ok = False
        message_ids = 7
        error = "400"
    assert may_have_arrived(NoText()) is True
    assert may_have_arrived(Odd()) is True
    with pytest.raises(RuntimeError):
        Unreadable().ok
    assert may_have_arrived(Unreadable()) is True


def test_the_state_of_what_a_sender_answers():
    assert state_of(SendResult(ok=True, message_ids=["a"])) is S.SENT
    assert state_of(True) is S.SENT
    assert state_of(None) is S.UNKNOWN and state_of(False) is S.UNKNOWN
    for state in S:
        assert state_of(state) is state and state_of(SendOutcome(state)) is state
        assert may_have_arrived(state) is (state in (S.SENT, S.UNKNOWN))
        assert may_have_arrived(SendOutcome(state)) is (state in (S.SENT, S.UNKNOWN))


def test_an_exception_is_never_a_delivery_whatever_it_carries():
    class Odd(RuntimeError):
        ok = True
    assert state_of(Odd("400")) is S.UNKNOWN and state_of(Odd("")) is S.UNKNOWN


def answered(status):
    request = httpx.Request("POST", "https://example.com/key-7")
    return httpx.HTTPStatusError("what it says is not read", request=request,
                                 response=httpx.Response(status, request=request))


def test_an_exception_is_read_by_its_class_and_its_status_and_never_by_its_text():
    assert [state_of(answered(code)) for code in (400, 403, 429, 499, 502, 503)] == [S.NOT_SENT] * 6
    assert [state_of(answered(code)) for code in (500, 504, 301, 599)] == [S.UNKNOWN] * 4
    for text in ("403 Forbidden", "ConnectError", "connection refused", FAMILIES_EXHAUSTED):
        assert state_of(RuntimeError(text)) is S.UNKNOWN                 # words anybody may write
    for text in ("ReadTimeout", "500", "timed out"):
        assert state_of(httpx.ConnectError(text)) is S.NOT_SENT
    assert state_of(ConnectionRefusedError()) is S.NOT_SENT and state_of(CredentialError()) is S.NOT_SENT
    assert state_of(refused("credential_invalid")) is S.NOT_SENT         # refused before there was a request

    class Mine(httpx.ConnectTimeout):
        pass
    assert state_of(Mine("x")) is S.NOT_SENT
    assert state_of_failure(RuntimeError) is S.UNKNOWN and state_of_failure(RuntimeError, "404") is S.NOT_SENT


def test_an_answer_that_says_ok_may_have_arrived():
    assert may_have_arrived(SendResult(ok=True, error="400")) is True
    assert SendOutcome(S.NOT_SENT).reached is False


def test_ok_that_is_not_the_literal_true_is_a_doubt():
    class Answer:
        ok = "yes"
        error = ""
        message_ids = ()
    assert state_of(Answer()) is S.UNKNOWN
