"""
cogno_gateway.ingress.deliveries — one webhook delivery, from "accepted" to a background task.

A provider wants its answer in seconds and a turn takes longer, so a host answers 202 and runs the turn
behind it. What happens to the delivery after that is only in the log, and these are the pieces that keep it
readable: what a delivery came to (:class:`IngestResult`), the fields that join its marks
(:func:`delivery_mark`, :func:`outbound_mark`), the one hand-over to the background
(:func:`schedule_deliveries`), and whether it may still be given back (:class:`Committed`).

**A mark never holds what a person wrote, nor whom the message is from.** The contact goes as a digest, and so
does the message id: a provider may encode the contact's number inside it, and on a web widget the browser
chooses it. The digest is the same on every line of one delivery, which is all a join needs.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Callable, Optional, Protocol, runtime_checkable

from cogno_gateway.ingress.ids import Digest, sender_sha
from cogno_gateway.ingress.registry import RegisteredChannel
from cogno_gateway.types import InboundMessage

__all__ = [
    "Committed",
    "InboundFailureSink",
    "InflightTracker",
    "IngestResult",
    "IngestStatus",
    "delivery_mark",
    "outbound_mark",
    "schedule_deliveries",
]

logger = logging.getLogger(__name__)

#: What a channel's name is made of.
_NAME_SHAPE = re.compile(r"[A-Za-z0-9._:=+/-]{0,200}")


class IngestStatus(str, Enum):
    """What one delivery came to."""

    UNKNOWN = "unknown"      # no channel under that key
    REJECTED = "rejected"    # the signature or the secret did not match
    IGNORED = "ignored"      # nothing to answer: an echo, an event nobody asked for
    ACCEPTED = "accepted"    # there is at least one message to run


@dataclass
class IngestResult:
    """One delivery, read. ``messages`` is all of it (a provider may batch several into one request) and
    ``message`` the first. ``received_at`` is taken before anything is read of the delivery, because later
    on nobody can tell how long it waited. What people wrote stays out of the ``repr``."""

    status: IngestStatus
    channel: Optional[RegisteredChannel] = None
    message: Optional[InboundMessage] = field(default=None, repr=False)
    messages: "list[InboundMessage]" = field(default_factory=list, repr=False)
    received_at: "Optional[datetime]" = None


class Committed:
    """May this delivery still be given back to the provider?

    ``done`` is set on ENTRY to anything that can leave a mark on the world, never on the way out: a task
    cancelled after a tool wrote and before the reply was ready has already changed something, and running
    the redelivery would change it twice."""

    __slots__ = ("done",)

    def __init__(self) -> None:
        self.done = False


@runtime_checkable
class InboundFailureSink(Protocol):
    """Where a delivery that was accepted and produced no turn is written down, for a count that outlives the
    log. Called from the handler of the failure itself, so the caller swallows whatever it raises."""

    async def record(self, *, tenant_id: str, channel: str, sender: str, message_id: str,
                     error: str, fallback_accepted_by_channel: bool) -> None:
        """Write one down.

        ``error`` is the exception's CLASS NAME, never its text, which can quote the contact.
        ``fallback_accepted_by_channel`` says that the provider took the "please try again" notice, not that
        the contact received it."""
        ...


class InflightTracker(Protocol):
    """Counts the deliveries being worked on, so a restart can wait for them."""

    def begin(self) -> object:
        """Start counting one, and return the token that ends it."""
        ...


# ── the marks ─────────────────────────────────────────────────────────────────────
def _sha(text: str, digest: Digest) -> str:
    try:
        return f"sha:{digest(text)}"
    except Exception:  # noqa: BLE001 — a log field is never the reason a delivery dies
        return "sha:"


def _name(channel: Any, digest: Digest, verbatim: bool) -> str:
    """A channel's name in a mark: as it is when it is shaped like one, ``sha:<digest>`` otherwise."""
    text = str(channel)
    return text if verbatim is True or _NAME_SHAPE.fullmatch(text) else _sha(text, digest)


def _message(message_id: Any, digest: Digest, verbatim: bool) -> str:
    """A message id in a mark: always ``sha:<digest>``, or nothing for a message that has none."""
    text = "" if message_id is None else str(message_id)
    return text if verbatim is True or not text else _sha(text, digest)


def _in_clear(recipient: Any, in_clear: "Optional[Callable[[str], bool]]") -> bool:
    if in_clear is None:
        return False
    try:
        text = str(recipient or "")
        return in_clear(text) is True and text.isprintable() and " " not in text
    except Exception:  # noqa: BLE001 — not said to be harmless: a digest
        return False


def delivery_mark(channel: str, sender: str, message_id: str, *, digest: Digest,
                  verbatim: bool = False) -> str:
    """The three fields that join the log lines of ONE inbound delivery.

    One definition, because a join key spelled at each line drifts the first time a field is added to one of
    them. ``accepted`` is written before the 202, ``started`` when the task begins and ``finished`` when it
    returns, so a ``started`` with no ``finished`` may simply be running still.

    ``digest`` writes the contact (:func:`~cogno_gateway.ingress.ids.sender_sha`) and the message id, so one
    that gives a short text keeps the line short. ``verbatim=True`` writes the channel and the message id as
    they came, whatever they hold, the contact's number and a line break included."""
    return (f"channel={_name(channel, digest, verbatim)} "
            f"sender_sha={sender_sha(channel, sender, digest=digest)} "
            f"message_id={_message(message_id, digest, verbatim)}")


def outbound_mark(channel: str, recipient: str, origin_message_id: str, *, digest: Digest,
                  in_clear: "Optional[Callable[[str], bool]]" = None, verbatim: bool = False) -> str:
    """:func:`delivery_mark` for the answer: the message id is the INBOUND one it replies to, so a log can say
    whether a given message was answered.

    ``in_clear(recipient)`` may name the ids that are nobody (a monitor's probe): only for a literal ``True``
    is the recipient written as ``to=<id>``. Everybody else is ``to_sha=<digest>``."""
    ends = f"message_id={_message(origin_message_id, digest, verbatim)}"
    name = _name(channel, digest, verbatim)
    if _in_clear(recipient, in_clear):
        return f"channel={name} to={recipient} {ends}"
    return f"channel={name} to_sha={sender_sha(channel, recipient, digest=digest)} {ends}"


# ── the hand-over ───────────────────────────────────────────────────────────────────
def schedule_deliveries(gateway: Any, result: Any, add_task: "Callable[..., Any]", *, digest: Digest,
                        inflight: "Optional[InflightTracker]" = None, any_status: bool = False,
                        verbatim: bool = False) -> int:
    """Hand every message of an ACCEPTED delivery to ``gateway.process``, and return how many.

    Call it inside the request, before the 202. The ``inbound_accepted`` line and the in-flight count
    (``inflight.begin()``) are then there even if the task never runs, which is the case they exist for.

    ``add_task(callable, *args, **kwargs)`` is the web framework's own. Each call is
    ``gateway.process(result.channel, message, batched=…)`` plus ``inflight_token`` with a tracker and
    ``received_at`` when the result has one. ``batched`` says the message has siblings: a framework that runs
    its background tasks one after another cannot hold the first to wait for the second.

    A result that is not :attr:`IngestStatus.ACCEPTED` schedules nothing, whatever messages it carries: they
    did not pass the channel's check. ``any_status=True`` skips that test."""
    if any_status is not True and getattr(result, "status", None) != IngestStatus.ACCEPTED:
        return 0
    batched = len(result.messages) > 1
    received_at = getattr(result, "received_at", None)
    for message in result.messages:
        logger.info("event=inbound_accepted %s batched=%s",
                    delivery_mark(getattr(message, "channel", ""), getattr(message, "sender", ""),
                                  getattr(message, "message_id", ""), digest=digest, verbatim=verbatim),
                    batched)
        extra: "dict[str, Any]" = {} if inflight is None else {"inflight_token": inflight.begin()}
        if received_at is not None:
            extra["received_at"] = received_at
        add_task(gateway.process, result.channel, message, batched=batched, **extra)
    return len(result.messages)
