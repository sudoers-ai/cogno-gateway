"""
cogno_gateway.polls — a poll that was sent, and the standing vote each member cast on it.

The adapters SEND a :class:`~cogno_gateway.types.Poll` and READ a :class:`~cogno_gateway.types.PollVote`
back, under an id the provider chose: the message id on WhatsApp, Telegram's own ``poll.id``. This
module is what joins the two. It keeps the poll with the ids it was sent under, so an inbound vote is
matched to the poll it answers (:meth:`PollStore.by_provider_message`,
:meth:`PollStore.by_provider_poll`), and one vote per member, so a member changing their mind REPLACES
their earlier vote (an upsert on the key) instead of stacking a second one.

**Three distinctions the count keeps.**

* ``selected is None`` means NOT READ: the member has a row, and what they chose is not known (they
  have not answered, or the provider's vote could not be read). It never counts as ``0`` for an option
  and is never itself an option: it is reported apart, in :attr:`PollResults.unread`.
* a ``retracted`` vote leaves the counts and is reported apart, in :attr:`PollResults.retracted`: a
  member who took their vote back is not a vote for anything.
* an option nobody chose is a real ``0``, listed as one.

**What is personal here.** A vote carries its member's id and WHAT they chose, so erasing a person
erases their votes (``identity_id``). A poll sent to one contact carries that contact in
``recipient`` and goes with them, since its question may quote them; a poll sent to a room names
nobody (``recipient=""``). ``tenant_id`` is the first field of both records, so everything one tenant
holds can be found by it.

:class:`PollStore` is the contract; a host that runs more than one process brings its own adapter over
a database, and counts with :func:`tally`, the one place those distinctions are written.
:class:`InMemoryPollStore` is the double for development and tests. Nothing here opens a connection or
writes a log line.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional, Protocol, Sequence, runtime_checkable

__all__ = ["InMemoryPollStore", "PollRecord", "PollResults", "PollStore", "PollVoteRecord", "tally"]


@dataclass(frozen=True)
class PollRecord:
    """One poll that was sent to a chat.

    ``channel`` is the adapter's name (``"whatsapp"``/``"telegram"``); ``conversation_id`` is the chat
    or room it went to; ``recipient`` is the host's id of the contact in a 1:1 and ``""`` in a room;
    ``persona_id`` is the host's id of who asked; ``options`` is the ordered choices;
    ``provider_message_id`` is the provider's id of the sent message (from ``SendResult.message_ids``) and
    ``provider_poll_id`` is Telegram's ``poll.id`` (``SendResult.poll_id``, ``""`` on WhatsApp).
    ``created_at`` is the store's to set: ``None`` on a record built to be created, an ISO-8601 string
    on one a database read back."""

    tenant_id: str
    poll_id: str
    channel: str
    conversation_id: str
    recipient: str
    persona_id: str
    question: str
    options: "tuple[str, ...]"
    multiple: bool
    provider_message_id: str
    provider_poll_id: str
    created_at: "Optional[str]" = None


@dataclass(frozen=True)
class PollVoteRecord:
    """One member's standing vote on one poll.

    The primary key is ``(tenant_id, poll_id, identity_id)``: a member holds at most one vote per poll
    and a second vote REPLACES the first. ``selected`` is the chosen options, or ``None`` for NOT READ,
    never an empty tuple standing in for "no answer". ``retracted`` is a vote taken back: it leaves the
    counts without becoming a zero. ``updated_at`` is the store's to set."""

    tenant_id: str
    poll_id: str
    identity_id: str
    selected: "Optional[tuple[str, ...]]"
    retracted: bool
    updated_at: "Optional[str]" = None


@dataclass(frozen=True)
class PollResults:
    """The reading of a poll's standing votes.

    ``counts`` has one entry per OPTION of the poll, ``0`` included; a not-read or retracted vote adds
    to none of them. ``unread`` is how many members have a row and no known answer; ``retracted`` how
    many took their vote back. ``voters`` is the ids whose vote counts, for the host to decide who may
    see them."""

    counts: "dict[str, int]" = field(default_factory=dict)
    unread: int = 0
    retracted: int = 0
    voters: "tuple[str, ...]" = ()


@runtime_checkable
class PollStore(Protocol):
    """Create a poll, find it by an id of the provider, record a member's vote (an upsert), and read
    the standing results."""

    async def create(self, rec: PollRecord) -> None:
        """Keep a newly sent poll. ``created_at`` is assigned by the store."""
        ...

    async def by_provider_message(self, tenant_id: str, channel: str,
                                  provider_message_id: str) -> "Optional[PollRecord]":
        """The poll whose sent message carries this provider message id, or ``None``."""
        ...

    async def by_provider_poll(self, tenant_id: str, channel: str,
                               provider_poll_id: str) -> "Optional[PollRecord]":
        """The poll with this provider poll id (Telegram), or ``None``. A blank ``provider_poll_id``
        NEVER matches: a WhatsApp poll is kept with an empty one."""
        ...

    async def record_vote(self, tenant_id: str, poll_id: str, identity_id: str, *,
                          selected: "Optional[Sequence[str]]", retracted: bool) -> None:
        """Upsert this member's vote on this poll: the most recent REPLACES the earlier one."""
        ...

    async def results(self, tenant_id: str, poll_id: str) -> PollResults:
        """The counts per option plus ``unread``/``retracted``/``voters`` (:class:`PollResults`)."""
        ...


def tally(options: "Sequence[str]",
          votes: "Sequence[tuple[str, Optional[Sequence[str]], bool]]") -> PollResults:
    """Fold the standing votes into a :class:`PollResults`. The ONE place the three distinctions are
    written, for the in-memory double and a database adapter alike, so the two cannot drift.

    ``votes`` is ``(identity_id, selected, retracted)`` per member. ``counts`` starts at ``0`` for every
    option; a ``retracted`` vote and a ``selected is None`` (not read) each add to their own bucket and
    to NO option; only a live selection counts for an option and makes a voter."""
    counts: "dict[str, int]" = {opt: 0 for opt in options}
    unread = 0
    retracted = 0
    voters: "list[str]" = []
    for identity_id, selected, is_retracted in votes:
        if is_retracted:
            retracted += 1
            continue
        if selected is None:            # NOT READ: never a 0 for an option, never an option
            unread += 1
            continue
        for opt in selected:
            counts[opt] = counts.get(opt, 0) + 1
        voters.append(identity_id)
    return PollResults(counts=counts, unread=unread, retracted=retracted, voters=tuple(voters))


class InMemoryPollStore:
    """Process-local polls and votes, for development and tests: lost on restart, not shared by
    workers."""

    def __init__(self) -> None:
        self._polls: "dict[tuple[str, str], PollRecord]" = {}
        self._votes: "dict[tuple[str, str, str], PollVoteRecord]" = {}

    async def create(self, rec: PollRecord) -> None:
        if not (rec.tenant_id and rec.poll_id):
            return
        self._polls[(rec.tenant_id, rec.poll_id)] = rec

    async def by_provider_message(self, tenant_id: str, channel: str,
                                  provider_message_id: str) -> "Optional[PollRecord]":
        for rec in self._polls.values():
            if (rec.tenant_id == tenant_id and rec.channel == channel
                    and rec.provider_message_id == provider_message_id):
                return rec
        return None

    async def by_provider_poll(self, tenant_id: str, channel: str,
                               provider_poll_id: str) -> "Optional[PollRecord]":
        # "The poll with no provider id" is not a lookup anyone means, and every WhatsApp poll is one.
        if not provider_poll_id:
            return None
        for rec in self._polls.values():
            if (rec.tenant_id == tenant_id and rec.channel == channel
                    and rec.provider_poll_id == provider_poll_id):
                return rec
        return None

    async def record_vote(self, tenant_id: str, poll_id: str, identity_id: str, *,
                          selected: "Optional[Sequence[str]]", retracted: bool) -> None:
        if not (tenant_id and poll_id and identity_id):
            return
        self._votes[(tenant_id, poll_id, identity_id)] = PollVoteRecord(
            tenant_id=tenant_id, poll_id=poll_id, identity_id=identity_id,
            selected=None if selected is None else tuple(selected),
            retracted=retracted)

    async def results(self, tenant_id: str, poll_id: str) -> PollResults:
        poll = self._polls.get((tenant_id, poll_id))
        options = poll.options if poll is not None else ()
        votes = [(v.identity_id, v.selected, v.retracted)
                 for (t, p, _i), v in self._votes.items()
                 if t == tenant_id and p == poll_id]
        return tally(options, votes)
