"""
cogno_gateway.relay.records — a contact that was passed to the sales team, and who took it.

One row is born when the notice about a contact is DELIVERED to the team: who the contact is, and which of
the host's agents passed it on. Nobody has taken it yet, and ``taken_by`` stays ``None`` until a person
says so (:meth:`SalesHandoffStore.take`): the first one wins, and whoever comes second is told who holds
it.

What is personal here: ``contact_id`` and ``taken_by`` are ids of people, so erasing a person erases the
rows about them and empties the ``taken_by`` they left. No phone, address or text is kept.
:class:`SalesHandoffStore` is the contract; :class:`InMemorySalesHandoffStore` is the double for
development and tests. Nothing here sends a message, opens a connection or writes a log line.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import List, Optional, Protocol, runtime_checkable

__all__ = [
    "InMemorySalesHandoffStore",
    "SalesHandoff",
    "SalesHandoffStore",
    "TAKE_ALREADY",
    "TAKE_NOT_FOUND",
    "TAKE_OK",
    "TAKE_OUTCOMES",
]

#: The closed set of what :meth:`SalesHandoffStore.take` answers.
TAKE_OK = "ok"
TAKE_ALREADY = "already_taken"
TAKE_NOT_FOUND = "not_found"
TAKE_OUTCOMES = (TAKE_OK, TAKE_ALREADY, TAKE_NOT_FOUND)

_MAX_PAGE = 1000


@dataclass(frozen=True)
class SalesHandoff:
    """One contact passed to the team. ``taken_by``/``taken_at`` are ``None`` while it waits: not taken,
    never "taken by nobody". ``notice_message_id`` is the provider's id of the notice, ``""`` when it gave
    none. The ids of people are not in the ``repr``."""

    tenant_id: str
    id: str
    contact_id: str = field(repr=False)
    persona_id: str = ""
    notice_message_id: str = field(default="", repr=False)
    taken_by: Optional[str] = field(default=None, repr=False)
    taken_at: Optional[datetime] = None
    created_at: Optional[datetime] = None


@runtime_checkable
class SalesHandoffStore(Protocol):
    """``(tenant_id, id)`` → the row."""

    async def record(self, handoff: "SalesHandoff") -> None:
        """Keep a new row. The caller makes a new ``id`` per delivered notice; an id that is already there
        is refused, so a call made twice never empties the ``taken_by`` of the first."""
        ...

    async def list(self, tenant_id: str, *, limit: int = 100) -> "List[SalesHandoff]":
        """The tenant's rows, the most recent first, at most ``limit``."""
        ...

    async def take(self, tenant_id: str, handoff_id: str, *, taken_by: str) -> "tuple[str, str]":
        """Take the row for ``taken_by``. Atomic: the first caller wins. Answers ``(outcome, who)``, with
        ``who`` the one that holds it on :data:`TAKE_ALREADY` and ``""`` on :data:`TAKE_NOT_FOUND`."""
        ...


def _when(row: SalesHandoff) -> datetime:
    """When the row was born, comparable: a moment with no timezone is read as UTC."""
    at = row.created_at or datetime.min
    return at if at.tzinfo is not None else at.replace(tzinfo=timezone.utc)


class InMemorySalesHandoffStore:
    """The rows of one process, for development and tests."""

    def __init__(self) -> None:
        self._rows: "dict[tuple[str, str], SalesHandoff]" = {}

    async def record(self, handoff: "SalesHandoff") -> None:
        if not all(str(v or "").strip() for v in (handoff.tenant_id, handoff.id, handoff.contact_id)):
            raise ValueError("a passed contact needs a tenant, an id and a contact")
        key = (handoff.tenant_id, handoff.id)
        if key in self._rows:
            raise ValueError("this id is already recorded")
        self._rows[key] = replace(handoff, created_at=handoff.created_at or datetime.now(timezone.utc))

    async def list(self, tenant_id: str, *, limit: int = 100) -> "List[SalesHandoff]":
        if not isinstance(limit, int) or isinstance(limit, bool):
            raise ValueError("a page is a whole number of rows")
        rows = [h for (t, _), h in self._rows.items() if t == tenant_id]
        rows.sort(key=lambda h: (_when(h), h.id), reverse=True)
        return rows[:max(0, min(limit, _MAX_PAGE))]

    async def take(self, tenant_id: str, handoff_id: str, *, taken_by: str) -> "tuple[str, str]":
        if not str(taken_by or "").strip():
            raise ValueError("somebody has to take it")
        row = self._rows.get((tenant_id, handoff_id))
        if row is None:
            return (TAKE_NOT_FOUND, "")
        if row.taken_by:
            return (TAKE_ALREADY, row.taken_by)
        self._rows[(tenant_id, handoff_id)] = replace(row, taken_by=taken_by,
                                                      taken_at=datetime.now(timezone.utc))
        return (TAKE_OK, taken_by)
