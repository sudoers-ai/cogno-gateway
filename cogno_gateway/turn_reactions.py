"""
cogno_gateway.turn_reactions — who reacted to an answer, one standing vote per (turn, member).

A channel delivers a 👍/👎 as :class:`~cogno_gateway.types.Reaction`: an emoji and the id of the
message it was put on. This module is what a host keeps of it once it knows which TURN that message
was. A 1:1 answer has one voter, so its feedback is that one vote. An answer given in a ROOM can
collect a vote from every member, so WHO voted is kept: the same member swapping 👍 for 👎 REPLACES
their own vote (an upsert on the key) instead of stacking a second one, and the host reads one
verdict off the votes that stand.

The voter is an ``identity_id``: the opaque id the HOST gives a person, never a phone number, a
display name or any other text a member wrote. A reactor with no id records nothing, because there is
nobody to attribute the vote to. The key starts with the tenant, so everything one tenant holds can
be found by ``tenant_id``.

:class:`TurnReactionStore` is the contract; a host that runs more than one process brings its own
adapter over a database. :class:`InMemoryTurnReactionStore` is the double for development and tests.
Nothing here opens a connection or writes a log line.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

__all__ = ["InMemoryTurnReactionStore", "TurnReaction", "TurnReactionStore"]


@dataclass(frozen=True)
class TurnReaction:
    """One member's standing vote on one turn.

    ``reaction`` is the verdict the host read off the emoji (``"LIKE"``/``"DISLIKE"``);
    ``identity_id`` is the host's own id for the member, never a phone number or free text."""

    identity_id: str
    reaction: str


@runtime_checkable
class TurnReactionStore(Protocol):
    """``(tenant_id, session_uuid, turn_n)`` → the standing votes, one per member.

    ``identity_id`` completes the primary key, so one member holds at most one vote per turn: a
    second reaction from the same member is an UPSERT, never a new row."""

    async def record(self, tenant_id: str, session_uuid: str, turn_n: int, *,
                     identity_id: str, reaction: str) -> None:
        """Upsert this member's vote on this turn (swapping 👍 for 👎 replaces it)."""
        ...

    async def votes(self, tenant_id: str, session_uuid: str, turn_n: int) -> "list[str]":
        """The standing reactions (``"LIKE"``/``"DISLIKE"``) on this turn, one per member."""
        ...


class InMemoryTurnReactionStore:
    """Process-local votes, for development and tests: lost on restart, not shared by workers."""

    def __init__(self) -> None:
        self._votes: "dict[tuple[str, str, int], dict[str, str]]" = {}

    async def record(self, tenant_id: str, session_uuid: str, turn_n: int, *,
                     identity_id: str, reaction: str) -> None:
        # A blank key or an anonymous reactor records nothing: without an id there is nobody to
        # attribute the vote to, and an empty string would make every anonymous member one voter.
        if not (tenant_id and session_uuid and identity_id):
            return
        self._votes.setdefault((tenant_id, session_uuid, int(turn_n)), {})[identity_id] = reaction

    async def votes(self, tenant_id: str, session_uuid: str, turn_n: int) -> "list[str]":
        return list(self._votes.get((tenant_id, session_uuid, int(turn_n)), {}).values())
