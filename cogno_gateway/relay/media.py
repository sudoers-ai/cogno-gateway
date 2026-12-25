"""
cogno_gateway.relay.media — a file the host made, behind a link that serves it once.

``OutboundMessage.media`` is sent by address: the one that downloads the bytes is the CHANNEL's server,
not the person who receives them. It has no session, no cookie and no header of the host, so the link
cannot be tied to an identity, and everything that protects the file is in the link itself:

* a token nobody can guess (:func:`new_token`), never written whole (:func:`token_digest`);
* a short window from the moment the file was made (``FetchPolicy.ttl_minutes``);
* a count of fetches (``FetchPolicy.max_fetches``): one download, and the margin the host gives a
  transport that fails half way. It counts fetches STARTED. Counting the finished ones would mean
  following the body to its end, and a download the channel cut would then never count.

**Refusing a link and erasing a file are two clocks.** An expired row still exists until the retention
sweep takes it (:meth:`InMemoryOutboundMediaStore.prune_older_than`), so :func:`decide` refuses it by its
AGE. A route that trusted the row to be gone would serve it for as long as the sweep takes.

**The three refusals look the same from outside.** Unknown, expired and exhausted are one answer to
whoever asked; :attr:`Claim.reason` is for the host's log. Telling them apart would let somebody who tries
tokens learn which ones exist.
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Collection, Optional

__all__ = [
    "Claim",
    "FetchPolicy",
    "InMemoryOutboundMediaStore",
    "MediaRecord",
    "decide",
    "new_token",
    "token_digest",
]

#: 32 bytes, about 256 bits. This is what protects a link nobody leaked; the window and the count protect
#: one that did leak, in a proxy's log or a cache.
_TOKEN_BYTES = 32
_TOKEN = re.compile(r"[A-Za-z0-9_-]{32,256}", re.ASCII)
_MAX_MINUTES = 366 * 24 * 60


def new_token() -> str:
    """A new link's token."""
    return secrets.token_urlsafe(_TOKEN_BYTES)


def token_digest(token: str, *, any_shape: bool = False) -> str:
    """What a log line may say of a token: its first 8 characters. Enough to match two lines of one
    request, and not enough to ask for the file.

    A text that does not have the shape of a token answers ``-``: it is whatever a stranger put in the
    address. ``any_shape=True`` cuts any text the same way, so a short one is written whole and a stranger
    chooses 8 characters of the log."""
    text = str(token or "")
    if any_shape is not True and not _TOKEN.fullmatch(text):
        return "-"
    return f"{text[:8]}…"


@dataclass(frozen=True)
class FetchPolicy:
    """For how long a link serves its file, and how many fetches it starts. Both are the host's to say."""

    ttl_minutes: int
    max_fetches: int

    def __post_init__(self) -> None:
        for value, top in ((self.ttl_minutes, _MAX_MINUTES), (self.max_fetches, 10 ** 6)):
            if not isinstance(value, int) or isinstance(value, bool) or not 0 < value <= top:
                raise ValueError("a link needs a window in minutes and a count of fetches, above zero")

    @property
    def staged_fetches(self) -> int:
        """The count a row is born with when its file is only being KEPT, for a later message to carry: it
        is already exhausted, so no link of it ever serves. Sending it means a copy under a new token."""
        return self.max_fetches


@dataclass(frozen=True)
class MediaRecord:
    """A file waiting to be fetched. The ``repr`` has neither the token, nor the name, nor the bytes."""

    token: str = field(repr=False)
    tenant_id: str
    filename: str = field(repr=False)
    mime: str
    content: bytes = field(repr=False)
    created_at: datetime
    fetches: int = 0


@dataclass(frozen=True)
class Claim:
    """The answer to one fetch. ``ok`` is what the client sees; ``reason`` is for the log: ``""``,
    ``unknown``, ``expired``, ``exhausted`` or ``unreadable``.

    **A refusal never carries the record, so it never carries the bytes.** It is made to go to a log line,
    and the type refuses to build one with a file in it."""

    ok: bool
    record: "Optional[MediaRecord]" = None
    reason: str = ""

    def __post_init__(self) -> None:
        if not self.ok and self.record is not None:
            raise ValueError("a refused claim cannot carry the record")


def decide(record: "Optional[MediaRecord]", *, now: datetime, policy: FetchPolicy) -> Claim:
    """Is this fetch served? Pure: no store, no clock of its own.

    The age is read before the count, so an expired link never spends a fetch. A row whose age or count
    cannot be read (a moment without a timezone against one with it, a count that is no number, a file made
    further in the future than the window is long) is refused as ``unreadable``."""
    if record is None:
        return Claim(ok=False, reason="unknown")
    window = timedelta(minutes=policy.ttl_minutes)
    try:
        age = now - record.created_at
        if age >= window:
            return Claim(ok=False, reason="expired")
        if age < -window or isinstance(record.fetches, bool) or record.fetches < 0:
            return Claim(ok=False, reason="unreadable")
        if record.fetches >= policy.max_fetches:
            return Claim(ok=False, reason="exhausted")
        if not record.fetches < policy.max_fetches:
            return Claim(ok=False, reason="unreadable")
    except (TypeError, OverflowError):
        return Claim(ok=False, reason="unreadable")
    return Claim(ok=True, record=record)


class InMemoryOutboundMediaStore:
    """The store of one process, and the shape a database one has to have. Every moment is passed in."""

    def __init__(self, policy: FetchPolicy) -> None:
        self._policy = policy
        self._rows: "dict[str, MediaRecord]" = {}

    async def put(self, record: MediaRecord) -> str:
        """Keep a file and answer its token. A row with no token or no tenant is refused: the first would
        answer an empty address, and the second is nobody's to erase. So is a token that already has a
        file, whose count of fetches would start again."""
        if not str(record.token or "").strip() or not str(record.tenant_id or "").strip():
            raise ValueError("a file needs a token and a tenant")
        if record.token in self._rows:
            raise ValueError("this token already has a file")
        self._rows[record.token] = record
        return record.token

    async def get(self, token: str) -> "Optional[MediaRecord]":
        """The row as it is, expired or not. For the host's own code, never for a route."""
        return self._rows.get(token)

    async def claim(self, token: str, *, now: datetime) -> Claim:
        """Decide one fetch and, only when it is served, count it. Counting first would let anybody spend
        the fetches of a link; counting after the bytes went would lose the ones that were cut."""
        verdict = decide(self._rows.get(token), now=now, policy=self._policy)
        if verdict.ok and verdict.record is not None:
            self._rows[token] = replace(verdict.record, fetches=verdict.record.fetches + 1)
        return verdict

    async def prune_older_than(self, hours: float, *, pinned: "Optional[Collection[str]]",
                               dry_run: bool = True, now: "Optional[datetime]" = None) -> int:
        """Erase the rows older than ``hours`` and answer how many there are. Only the literal
        ``dry_run=False`` erases, and what it erases is exactly what the dry run counts.

        ``pinned`` is the tokens a message still to be sent points at: their files stay whatever their age.
        ``None`` says that is not known, and then nothing is counted nor erased. A row whose age cannot be
        read is kept."""
        if isinstance(hours, bool) or not isinstance(hours, (int, float)) or not 0 < hours <= 10 ** 6:
            raise ValueError("a retention is a number of hours above zero")
        if pinned is None:
            return 0
        limit = (now or datetime.now(timezone.utc)) - timedelta(hours=hours)

        def _old(row: MediaRecord) -> bool:
            try:
                return row.created_at < limit
            except TypeError:
                return False
        old = [t for t, row in self._rows.items() if _old(row) and t not in pinned]
        if dry_run is False:
            for token in old:
                self._rows.pop(token, None)
        return len(old)
