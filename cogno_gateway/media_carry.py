"""
cogno_gateway.media_carry — the image a member drops in a room just before calling the bot.

A person who wants an opinion on a photo often sends TWO messages to the room: the photo, and then
«@bot what do you think of this?». A host that answers a room only when it is called runs nothing for
the first one, and the second carries no media, so the bot answers that it cannot see any image. When
the photo and the mention ride the SAME message nothing is missing; this closes only the gap between
the two.

What it is, and nothing more:

* a SHORT, in-memory, never-persisted cache. It lives for the span between two messages; a restart, or
  the second message reaching another worker, loses it, and the turn then runs on the text alone;
* keyed by ``(tenant, channel, room, author)``: another member's media never enters this author's
  turn, and neither does this author's media from another room;
* holding only the LAST image or document of that author (:data:`CARRY_KINDS`);
* for a window (:data:`TTL_S`), past which nothing is carried;
* consumed ONCE: :meth:`GroupMediaCarry.take` pops, so a second call never re-reads the same image.

A host calls :meth:`GroupMediaCarry.remember` for a room message that did not call the bot and
:func:`carriable` says is worth it, and :meth:`GroupMediaCarry.take` on the message that did, when it
brings no image of its own. What it gets back is read as an attachment of that message.

No ``await`` runs between a read and a write here, so concurrent turns of ONE event loop share a cache
with no lock. It holds the opaque ``MediaRef`` the channel minted and the message kind: nothing in it
reaches a log.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from cogno_gateway.types import MessageKind

__all__ = ["CARRY_KINDS", "TTL_S", "CarriedMedia", "GroupMediaCarry", "carriable"]

#: The kinds that are read as an attachment of the next question. Audio, video, a sticker and a
#: location are not.
CARRY_KINDS = frozenset({MessageKind.IMAGE, MessageKind.DOCUMENT})

#: How long a dropped image waits for its mention: long enough for a photo and a question sent as two
#: messages, short enough that a photo from minutes ago is not read into an unrelated question.
TTL_S = 120.0


def carriable(msg: Any) -> bool:
    """Does this message carry media worth keeping for its author's next call? An image or a document
    (:data:`CARRY_KINDS`) with a media ref. The one reader of the kind rule."""
    return getattr(msg, "media", None) is not None and getattr(msg, "kind", None) in CARRY_KINDS


@dataclass
class CarriedMedia:
    """What :meth:`GroupMediaCarry.take` hands back: the media ref, its kind, and when it was kept."""

    media: Any
    kind: Any
    ts: float


class GroupMediaCarry:
    """The last image or document each ``(tenant, channel, room, author)`` dropped without calling the
    bot. ``ttl_s`` is the window and ``clock`` where it reads the time."""

    def __init__(self, *, ttl_s: float = TTL_S, clock: Callable[[], float] = time.time) -> None:
        self._ttl_s = ttl_s
        self._clock = clock
        self._by_key: "dict[tuple[str, str, str, str], CarriedMedia]" = {}

    @staticmethod
    def _key(tenant_id: str, channel: str, room: str, author: str
             ) -> "tuple[str, str, str, str]":
        return (str(tenant_id or ""), str(channel or ""), str(room or ""), str(author or ""))

    def remember(self, tenant_id: str, channel: str, room: str, author: str, *,
                 media: Any, kind: Any) -> None:
        """Keep this media as the author's last drop in this room, replacing any earlier one. Expired
        entries are pruned on the way in, so the cache never outgrows the rooms that are speaking."""
        now = self._clock()
        if self._ttl_s >= 0:
            self._by_key = {k: v for k, v in self._by_key.items()
                            if now - v.ts <= self._ttl_s}
        self._by_key[self._key(tenant_id, channel, room, author)] = CarriedMedia(media, kind, now)

    def take(self, tenant_id: str, channel: str, room: str, author: str
             ) -> "Optional[CarriedMedia]":
        """POP and return this author's last drop in this room if it is within the window, else
        ``None`` (a stale one is dropped). A second call returns ``None`` until new media is kept."""
        entry = self._by_key.pop(self._key(tenant_id, channel, room, author), None)
        if entry is None:
            return None
        if self._clock() - entry.ts > self._ttl_s:
            return None
        return entry
