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
everything it does not recognise is ``UNKNOWN``. Nothing here opens a connection or writes a log line.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from cogno_gateway.net import FAMILIES_EXHAUSTED
from cogno_gateway.types import ANIMATION_UNSUPPORTED

__all__ = ["DeliveryState", "SendOutcome", "may_have_arrived", "state_of"]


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
    asked at all; ``answer`` is then what it returned, or the exception it raised. ``answer`` is left out
    of the ``repr``: an exception of the HTTP client may quote the request it is about."""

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


#: What an error says when the request went out and its answer was lost: the message may be there.
_ANSWER_LOST = ("readtimeout", "writetimeout", "readerror", "writeerror", "remoteprotocolerror",
                "server disconnected", "timed out")
#: A 500 or a 504, as the channels word it: at the start, or quoted by the HTTP client. The provider
#: may have acted on the request before it broke, or its proxy stopped waiting for it.
_ANSWER_UNSURE = re.compile(r"(?:^|')50[04]\b")
#: An answer that says the provider did not take the message: any 4xx, a 502, a 503.
_REFUSED = re.compile(r"(?:^|')(?:4\d\d|50[23])\b", re.ASCII)
#: What a connection that never opened says: no byte of the request left.
_NEVER_OPENED = ("connecterror", "connecttimeout", "pooltimeout", "all connection attempts failed",
                 "connection refused", FAMILIES_EXHAUSTED)
#: The refusals the adapters of this package give before any call.
_NEVER_CALLED = frozenset({"poll_unsupported", ANIMATION_UNSUPPORTED})


def _known_to_have_left(answer: Any) -> bool:
    if isinstance(answer, BaseException):
        text = str(answer)
        if _ANSWER_UNSURE.search(text):
            return True
        text = f"{type(answer).__name__} {text}"
        if isinstance(answer, (TimeoutError, ValueError)):
            return "connect" not in type(answer).__name__.lower()
    else:
        if getattr(answer, "ok", False) or any(getattr(answer, "message_ids", None) or ()):
            return True
        text = str(getattr(answer, "error", "") or "")
        if not text.strip() or _ANSWER_UNSURE.search(text):
            return True
    return any(mark in text.lower() for mark in _ANSWER_LOST)


def _known_not_to_have_left(answer: Any) -> bool:
    if isinstance(answer, BaseException):
        text, name = str(answer), type(answer).__name__.lower()
    else:
        text, name = str(getattr(answer, "error", "") or ""), ""
    said = f"{name} {text.lower()}"
    return (text in _NEVER_CALLED or _REFUSED.search(text) is not None
            or any(mark in said for mark in _NEVER_OPENED))


def may_have_arrived(answer: Any, *, unlisted_is_refused: bool = False) -> bool:
    """May the message have reached the chat although the send did not say so? ``answer`` is what the
    channel returned, or the exception it raised.

    True for an accepted send, for one that delivered a part, for an answer lost on the way back (a read
    timeout, a connection cut after the request, an answer that could not be read; an EMPTY error text
    is how a timeout reads), and for a 500 or a 504, which do not say whether the request was acted on.
    False only for what is known not to have arrived: a refusal of the provider (any 4xx, a 502, a 503),
    a connection that never opened, a kind of message the adapter refuses before any call. A second
    attempt is then taken not to repeat the message.

    An answer in neither list is a doubt, so it is True. ``unlisted_is_refused=True`` reads it as a
    refusal instead: an error nobody listed is then sent again, and may arrive twice."""
    if isinstance(answer, DeliveryState):
        return answer in (DeliveryState.SENT, DeliveryState.UNKNOWN)
    if isinstance(answer, SendOutcome):
        return answer.state in (DeliveryState.SENT, DeliveryState.UNKNOWN)
    try:
        if _known_to_have_left(answer):
            return True
        return unlisted_is_refused is not True and not _known_not_to_have_left(answer)
    except Exception:  # noqa: BLE001 — an answer that cannot even be read is a doubt
        return True


def state_of(answer: Any, *, unlisted_is_refused: bool = False) -> DeliveryState:
    """The state of a send, off what its channel answered or raised.

    ``SENT`` needs the literal ``ok=True`` (or a bare ``True``). ``None`` and a bare ``False`` are
    ``UNKNOWN``: neither says whether the message left. Everything else is read by
    :func:`may_have_arrived`, with the same ``unlisted_is_refused``."""
    if isinstance(answer, DeliveryState):
        return answer
    if isinstance(answer, SendOutcome):
        return answer.state
    if answer is True:
        return DeliveryState.SENT
    if not isinstance(answer, BaseException) and getattr(answer, "ok", False) is True:
        return DeliveryState.SENT
    if may_have_arrived(answer, unlisted_is_refused=unlisted_is_refused):
        return DeliveryState.UNKNOWN
    return DeliveryState.NOT_SENT
