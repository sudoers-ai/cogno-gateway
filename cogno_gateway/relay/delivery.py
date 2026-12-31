"""
cogno_gateway.relay.delivery — what became of a message, in four answers and never in two.

"Did it go out?" is asked to decide something: whether to tell a person it was sent, whether to count
it, whether to try again. A boolean answers all three badly, because a request whose answer was lost
is neither a yes nor a no: telling somebody it was delivered may be a lie, and sending it again may
put it on the phone twice. So a send ends in one of four states (:class:`DeliveryState`):

* ``SENT`` — the channel accepted it;
* ``REHEARSED`` — recorded and NOT sent, because the company is a rehearsal one;
* ``NOT_SENT`` — it certainly did not arrive, so another attempt cannot repeat it;
* ``UNKNOWN`` — it may have arrived: never reported as delivered, never sent again on its own.

Only ``SENT`` is true. :func:`state_of` reads the state off what a channel answered or raised, and
everything it does not recognise is ``UNKNOWN``. An exception is read by its class and by the status of its
answer (:func:`state_of_failure`), never by its text, which may quote the request. Nothing here opens a
connection or writes a log line.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from cogno_gateway.credential import CREDENTIAL_INVALID
from cogno_gateway.failure import failure_status
from cogno_gateway.net import FAMILIES_EXHAUSTED
from cogno_gateway.types import ANIMATION_UNSUPPORTED

__all__ = ["DeliveryState", "SendOutcome", "may_have_arrived", "state_of", "state_of_failure"]


class DeliveryState(str, Enum):
    """How one send ended. ``bool()`` is ``True`` for :attr:`SENT` alone, so a caller that tests the
    state as if it were a yes or a no never reads a rehearsal, a failure or a doubt as a delivery."""

    SENT = "sent"
    REHEARSED = "rehearsed"
    NOT_SENT = "not_sent"
    UNKNOWN = "unknown"

    def __bool__(self) -> bool:
        return self is DeliveryState.SENT


@dataclass(frozen=True)
class SendOutcome:
    """One send, as its caller reads it.

    ``reason`` is a word of a closed set (:data:`cogno_gateway.relay.notifier.REASONS`), for a log line
    or a decision, and ``""`` when the channel accepted the message. ``reached`` says the channel was
    asked at all; ``answer`` is then what it returned, or the exception it raised with its class and its
    status for a message (:func:`cogno_gateway.failure.without_text`). ``answer`` is left out of the
    ``repr``: what a provider says may repeat what it was sent."""

    state: DeliveryState
    reason: str = ""
    reached: bool = False
    answer: Any = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.state, DeliveryState):
            raise ValueError("a send ends in a DeliveryState")

    def __bool__(self) -> bool:
        return self.state is DeliveryState.SENT

    @property
    def may_retry(self) -> bool:
        """May the same message be sent again without a risk of repeating it?"""
        return self.state is DeliveryState.NOT_SENT

    def accepted(self, *, rehearsed_counts: bool = False) -> bool:
        """Was it sent? With ``rehearsed_counts=True`` a rehearsal answers yes too, for a flow that has
        to be walked to its end in a rehearsal company. Unsafe anywhere else: nobody received it."""
        return self.state is DeliveryState.SENT or (
            rehearsed_counts is True and self.state is DeliveryState.REHEARSED)


#: What an error says when the request went out and its answer was lost: the message may be there, whatever
#: else the same text says. By the class of the error or in the words of the system ("[Errno 104] Connection
#: reset by peer").
_ANSWER_LOST = ("readtimeout", "writetimeout", "readerror", "writeerror", "remoteprotocolerror", "closeerror",
                "server disconnected", "peer closed connection", "timed out", "connectionreset",
                "connection reset", "brokenpipe", "broken pipe", "connectionaborted", "connection abort")
#: A 500 or a 504, as the channels word it: at the start, or quoted by the HTTP client. The provider
#: may have acted on the request before it broke, or its proxy stopped waiting for it.
_ANSWER_UNSURE = re.compile(r"(?:^|')50[04]\b")
#: An answer that says the provider did not take the message: any 4xx, a 502, a 503.
_REFUSED = re.compile(r"(?:^|')(?:4\d\d|50[23])\b", re.ASCII)
#: What a connection that never opened says: no byte of the request left.
_NEVER_OPENED = ("connecterror", "connecttimeout", "pooltimeout", "all connection attempts failed",
                 "connection refused", FAMILIES_EXHAUSTED)
#: The refusals the adapters of this package give before any call.
_NEVER_CALLED = frozenset({"poll_unsupported", ANIMATION_UNSUPPORTED, CREDENTIAL_INVALID})
#: The exceptions that say the same of a request that never left, by the name of their class or of one it
#: descends from.
_NEVER_LEFT = frozenset({"ConnectError", "ConnectTimeout", "PoolTimeout", "ConnectionRefusedError",
                         "CredentialError"})


def state_of_failure(kind: type, status: str = "none") -> DeliveryState:
    """The state of a send that RAISED, off the class of the exception and the status of its answer, as
    :func:`cogno_gateway.failure.failure_status` gives it. ``NOT_SENT`` for a refusal of the provider (any
    4xx, a 502, a 503) and for a request that never left; every other one is a doubt."""
    if status.isdigit():
        return DeliveryState.NOT_SENT if _REFUSED.match(status) else DeliveryState.UNKNOWN
    named = {base.__name__ for base in kind.__mro__}
    return DeliveryState.NOT_SENT if named & _NEVER_LEFT else DeliveryState.UNKNOWN


def _known_not_to_have_left(answer: Any) -> bool:
    if isinstance(answer, BaseException):
        return state_of_failure(type(answer), failure_status(answer)) is DeliveryState.NOT_SENT
    if getattr(answer, "ok", False) or any(getattr(answer, "message_ids", None) or ()):
        return False
    text = str(getattr(answer, "error", "") or "")
    said = text.lower()
    if _ANSWER_UNSURE.search(text) or any(mark in said for mark in _ANSWER_LOST):
        return False
    return (text in _NEVER_CALLED or _REFUSED.search(text) is not None
            or any(mark in said for mark in _NEVER_OPENED))


def may_have_arrived(answer: Any) -> bool:
    """May the message have reached the chat although the send did not say so? ``answer`` is what the
    channel returned, or the exception it raised.

    True for an accepted send, for one that delivered a part, for an answer lost on the way back (a read
    timeout, a connection cut after the request, an answer that could not be read; an EMPTY error text
    is how a timeout reads), and for a 500 or a 504, which do not say whether the request was acted on.
    False only for what is known not to have arrived: a refusal of the provider (any 4xx, a 502, a 503),
    a connection that never opened, a kind of message the adapter refuses before any call. A second
    attempt is then taken not to repeat the message.

    An answer nobody listed is a doubt, so it is True."""
    if isinstance(answer, DeliveryState):
        return answer in (DeliveryState.SENT, DeliveryState.UNKNOWN)
    if isinstance(answer, SendOutcome):
        return answer.state in (DeliveryState.SENT, DeliveryState.UNKNOWN)
    try:
        return not _known_not_to_have_left(answer)
    except Exception:  # noqa: BLE001 — an answer that cannot even be read is a doubt
        return True


def state_of(answer: Any) -> DeliveryState:
    """The state of a send, off what its channel answered or raised.

    ``SENT`` needs the literal ``ok=True`` (or a bare ``True``). ``None`` and a bare ``False`` are
    ``UNKNOWN``: neither says whether the message left. Everything else is read by
    :func:`may_have_arrived`."""
    if isinstance(answer, DeliveryState):
        return answer
    if isinstance(answer, SendOutcome):
        return answer.state
    if answer is True:
        return DeliveryState.SENT
    if not isinstance(answer, BaseException) and getattr(answer, "ok", False) is True:
        return DeliveryState.SENT
    return DeliveryState.UNKNOWN if may_have_arrived(answer) else DeliveryState.NOT_SENT
