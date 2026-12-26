"""
cogno_gateway.rooms.live.words — the words of ONE language that a bot listens for before it speaks unasked.

What is read in a line is a CLOSED list and never a model's opinion: is it a question, whom does it call,
does it tell sad news, does it ask the bot to stop. :class:`Words` is the shape of those lists for one
language, :data:`~cogno_gateway.rooms.live.portuguese.PORTUGUESE` is one of them, and
:class:`~cogno_gateway.rooms.live.reader.LineReader` is what reads with them.

There is no default language. A list of another language finds nothing in a line, and «nothing» is the
answer that lets a bot speak over somebody's loss, so the host says which one its rooms speak.

Every entry is written FOLDED (lower case, no accents), because the line is folded before it is read. A
«pattern» is a regular expression with no capturing group in it, whose cost grows with the line and no
faster.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

__all__ = ["Words"]


@dataclass(frozen=True)
class Words:
    """The closed lists of one language. None has a default: a list somebody forgot would be a brake that
    is not there.

    **A question, and whom it is for**

    * ``question_openers`` — what opens a question that has no «?». Only words that ASK: one that also opens
      a comment turns the comment into a question;
    * ``whole_room`` — words that call everybody, in the place of a name;
    * ``greeting``, ``you`` — patterns: what may stand before a name, and «you» for one person;
    * ``sentence_openers`` — words that stand before a comma and are nobody's name;
    * ``not_a_call`` — a pattern: what, right before a name that ENDS a question, makes the name what the
      question is about and not whom it is for.

    **When to leave the room alone**

    * ``settles`` — how each side of an arrangement between two people closes it, at the start of a line;
    * ``sad`` — a death, or somebody gravely ill. Whatever is in doubt belongs in the list.

    **A request to stop**, read clause by clause

    * ``stop`` — requests that are clear on their own, at the start of a clause;
    * ``stop_when_told`` — a WHOLE clause that is a request only when the bot is the one told;
    * ``stop_alone`` — the same, too short to be read unless the whole clause is one of them; those in
      ``stop_alone_last`` count only in the line's last clause;
    * ``stop_only_first`` — of ``stop_when_told``, the clauses that count only as the line's first: further
      on they tell of something else;
    * ``tells`` — a pattern: what, right after the bot's name with no pause, says something ABOUT the bot;
    * ``stop_hint`` — a pattern every request holds: a line without it is not looked at further.

    **The bot**

    * ``bot`` — what members call any bot;
    * ``polite`` — courtesies around a request, each one or more words;
    * ``silence`` — the words a model writes to say that it says nothing."""

    question_openers: "tuple[str, ...]"
    whole_room: "frozenset[str]"
    greeting: str
    you: str
    sentence_openers: "frozenset[str]"
    not_a_call: str
    settles: "re.Pattern[str]"
    sad: "re.Pattern[str]"
    stop: "re.Pattern[str]"
    stop_when_told: "re.Pattern[str]"
    stop_alone: "frozenset[str]"
    stop_alone_last: "frozenset[str]"
    stop_only_first: "re.Pattern[str]"
    tells: "re.Pattern[str]"
    stop_hint: "re.Pattern[str]"
    bot: "frozenset[str]"
    polite: "tuple[str, ...]"
    silence: "tuple[str, ...]"
