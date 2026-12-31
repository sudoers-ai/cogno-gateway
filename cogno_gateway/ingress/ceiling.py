"""
cogno_gateway.ingress.ceiling — how much of what one sender wrote is read.

One process reads for every tenant, and a channel hands over whatever somebody pasted into it. So the text
that is read at a time has a ceiling, twice:

* one MESSAGE (:func:`bounded_message`), as soon as the adapter has parsed it and before anything reads it;
* one TURN (:func:`bounded_turn`), because a turn joins the messages that arrived together
  (:class:`~cogno_gateway.ingress.window.InboundWindow`), and a recording or a file is text only after the
  door.

Over the ceiling the BEGINNING is read, and one line of the log says how long the text was, never what it
said. At or under it the very same object comes back. A length is in characters, as Python counts them, so no
cut leaves half of one. The numbers are the host's: neither has a default.
"""

from __future__ import annotations

import logging
from dataclasses import replace

from cogno_gateway.ingress.ids import log_name
from cogno_gateway.types import InboundMessage

__all__ = ["bounded_message", "bounded_turn"]

logger = logging.getLogger(__name__)


def _must_be_a_ceiling(max_chars: int) -> None:
    if type(max_chars) is not int or max_chars < 1:
        raise ValueError("max_chars must be a positive integer")


def bounded_message(msg: InboundMessage, *, max_chars: int) -> InboundMessage:
    """``msg`` with its ``text``, and the ``title`` of the option its sender tapped, cut at ``max_chars``. At
    or under it, ``msg`` itself.

    A caption arrives in ``text``, except on the web widget, where it stays beside its file
    (``media.caption``) and is not cut here. Neither is ``reply_to``, which quotes another message."""
    _must_be_a_ceiling(max_chars)
    text, tapped = msg.text or "", msg.selection
    title = (tapped.title or "") if tapped is not None else ""
    longest = max(len(text), len(title))
    if longest <= max_chars:
        return msg
    logger.warning("event=inbound_text_cut channel=%s chars=%d", log_name(msg.channel), longest)
    return replace(msg, text=text[:max_chars],
                   selection=None if tapped is None else replace(tapped, title=title[:max_chars]))


def bounded_turn(text: str, *, max_chars: int, channel: str) -> str:
    """What ONE turn reads of ``text``: the same object up to ``max_chars``, and over it its beginning.
    Whoever searches something with that text before the turn searches with this one. ``channel`` is only for
    the log."""
    _must_be_a_ceiling(max_chars)
    if len(text or "") <= max_chars:
        return text
    logger.warning("event=turn_text_cut channel=%s chars=%d", log_name(channel), len(text))
    return text[:max_chars]
