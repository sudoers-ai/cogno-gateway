"""
cogno_gateway.rooms.live.reader — what a line of the room says, by closed lists and no model.

A :class:`LineReader` reads with one language's :class:`~cogno_gateway.rooms.live.words.Words`. Everything
here is a pure function of the text: nothing is stored, logged or raised about it, a text that is missing
says nothing, and the work grows with the line and no faster, whatever somebody pastes into the room.

What members write and what they are called is only ever COMPARED. No name goes into a pattern, so a display
name chosen to look like one reads as the letters in it.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Callable, Iterable

from cogno_gateway.rooms.live.words import Words

__all__ = ["LineReader", "up_to_first_question"]

_LETTERS = re.compile(r"[^\W\d_]+")
_WORD = re.compile(r"\w+")
#: What parts a line into clauses. «@» stays: a mention is a courtesy around a request.
_CLAUSE_END = re.compile(r"[^\w\s@]+|\n+")
_AT_SOMEBODY = re.compile(r"@\w+")
#: What may close a question after its «?»: quotes, brackets and emphasis, then a space or the end. What
#: follows is not the rest of a word or of a link.
_QUESTION_END = re.compile(r"\?[?!]*[\"'»”’)\]*_]*(?=\s|$)")
#: A mark a model writes alone, in brackets, in the place of a text.
_BRACKETED = re.compile(r"\[[\w \-]{1,30}\]")


def _text(value: Any) -> str:
    return str(value or "")


def up_to_first_question(text: str) -> str:
    """The text up to its FIRST question, the rest dropped; whole when it asks nothing."""
    said = _text(text)
    at = said.find("?")
    while at >= 0:
        end = _QUESTION_END.match(said, at)
        if end is not None:
            return said[:end.end()]
        while at < len(said) and said[at] in "?!":      # no later «?» of the same run can end one either
            at += 1
        at = said.find("?", at)
    return said


def _plain(text: str) -> str:
    """The text in printable ASCII with its CASE kept, one space between words: a capital is what tells an
    unknown name from a word."""
    split = unicodedata.normalize("NFKD", text)
    return " ".join("".join(c for c in split if 32 <= ord(c) < 127).split())


class LineReader:
    """Reads the lines of a room in one language.

    * ``words`` — the lists (:data:`~cogno_gateway.rooms.live.portuguese.PORTUGUESE`, or the host's own);
    * ``fold`` — the host's one fold for comparing texts: lower case, no accents;
    * ``bot_words`` — what members call THIS bot in every room, besides ``words.bot`` and the names of a
      room's persona. ``()`` says there is nothing else."""

    def __init__(self, words: Words, *, fold: "Callable[[str], str]", bot_words: "Iterable[str]") -> None:
        if isinstance(bot_words, str):
            raise ValueError("bot_words must be a collection of words, not one string")
        self._words, self.fold = words, fold
        self._bot_words = (*sorted(words.bot), *bot_words)
        openers = "|".join(re.escape(o).replace(r"\ ", r"\s+") for o in words.question_openers)
        self._opens_question = re.compile(rf"\W*(?:{openers})\b")
        greeting, you = words.greeting, words.you
        # Whom a line calls, in the order a name can stand: each pattern gives the ONE word that would be it.
        self._called_first = (
            re.compile(rf"^\W*([^\W\d_]+)(?: \w+)?(?:\s*[,:!]| {you}\b)"),
            re.compile(rf"^\W*{greeting}\W+([^\W\d_]+)\b"),
        )
        self._called_last = re.compile(r",\s*([^\W\d_]+)\W*$")
        self._first_word = re.compile(r"\W*([^\W\d_]+)\b")
        self._last_word = re.compile(r"\s([^\W\d_]+)\W*$")
        self._not_a_call = re.compile(rf"\b{words.not_a_call}\s+$")
        self._stranger = re.compile(
            rf"\W*(?:(?i:{greeting})\W+)?([^\W\d_]{{2,}}(?: [A-Z][^\W\d_]+)?),( .*\b(?i:{you})\b)?")
        self._greeting = re.compile(greeting)
        self._polite = [tuple(p.split()) for p in words.polite]
        silence = "|".join(re.escape(w) for w in words.silence)
        self._silence_mark = re.compile(rf"\[\s*(?:{silence})\s*\]")
        self._silence_alone = re.compile(rf"\W*(?:{silence})\W*")

    # ── the text, folded ─────────────────────────────────────────────────────────────────────────
    def _folded(self, text: Any) -> str:
        return self.fold(_text(text))

    def _flat(self, text: Any) -> str:
        return " ".join(self._folded(text).split())

    def name_words(self, labels: "Iterable[Any]", *, first_only: bool) -> "set[str]":
        """The folded words of three letters or more of these display names, or the first of each."""
        out: "set[str]" = set()
        for label in labels:
            words = [w for w in _LETTERS.findall(self._folded(label)) if len(w) >= 3]
            out.update(words[:1] if first_only else words)
        return out

    # ── a question ───────────────────────────────────────────────────────────────────────────────
    @staticmethod
    def ends_in_question(text: Any) -> bool:
        """Is «?» the last mark of the text that means anything? What decorates the end is skipped: «ok? 😊»
        and «ok?!» ask, «ok!» does not."""
        for c in reversed(_text(text)):
            if c == "?":
                return True
            if c.isalnum() or c == "_":
                return False
        return False

    def is_question(self, text: Any) -> bool:
        """Is this line a question: it ends in «?», or it opens by asking the room something
        (``question_openers``)?"""
        return self.ends_in_question(text) or self._opens_question.match(self._folded(text)) is not None

    # ── whom it is for, by name ──────────────────────────────────────────────────────────────────
    def addressed_to(self, text: Any, members: "Iterable[Any]") -> str:
        """WHOM the line calls by name: the folded name, ``""`` for nobody. Two readings:

        * somebody of the conversation (``members``: the display names of the OTHER authors in the room's
          lines) where one is called: first, before a comma or «you», after a greeting, or last, after a
          comma. In a QUESTION being first or last is enough, unless what comes before the last one makes
          the question ABOUT them (``not_a_call``);
        * a name nobody in the lines has, only first and before a comma, in a QUESTION to one person: with
          «you» after it, or with a capital when it is no word that opens a sentence.

        A word for the whole room anywhere in the question undoes what the comma or the «you» of a known
        name does not say. The name may be the BOT's: :meth:`calls_another` compares them all."""
        known, stranger = self._called(text, members)
        return min(known) if known else stranger

    def _called(self, text: Any, members: "Iterable[Any]") -> "tuple[set[str], str]":
        """EVERY name each of the two readings of :meth:`addressed_to` finds."""
        line = self._flat(text)
        one_person = self.is_question(text) and not self._words.whole_room & set(_WORD.findall(line))
        called = {m.group(1) for m in (p.search(line) for p in self._called_first) if m is not None}
        last = self._called_last.search(line)
        if last is not None:
            called.add(last.group(1))
        if one_person:
            first = self._first_word.match(line)
            if first is not None:
                called.add(first.group(1))
            last = self._last_word.search(line)
            if last is not None and self._not_a_call.search(line, 0, last.start(1)) is None:
                called.add(last.group(1))
        stranger = self._stranger_called(text) if one_person else ""
        return called & self.name_words(members, first_only=True), stranger

    def _stranger_called(self, text: Any) -> str:
        """A second word counts as part of the name only with its capital: «Maria Clara, você vem?», and not
        «ah legal, você vem?»."""
        m = self._stranger.match(_plain(_text(text)))
        if m is None or self._greeting.fullmatch(self._folded(m.group(1))):
            return ""
        who = self._flat(m.group(1)).split(" ")[0]
        if m.group(2) is None and (not m.group(1)[0].isupper() or who in self._words.sentence_openers):
            return ""
        return who

    def calls_another(self, text: Any, members: "Iterable[Any]", names: "Iterable[Any]" = ()) -> bool:
        """Does the line call a PERSON by name? ``names`` are the ones the room's persona answers to. One name
        that is not among them is enough, whoever else is called: a member who shares the bot's name does not
        hide the others."""
        known, stranger = self._called(text, members)
        return bool({*known, stranger} - {""} - self.name_words((*names, *self._bot_words), first_only=True))

    def is_only_a_name(self, text: Any, names: "Iterable[Any]") -> bool:
        """Is one of these names all the text says?"""
        said = _WORD.findall(self._folded(text))
        return bool(said) and any(_WORD.findall(self._folded(name)) == said for name in names)

    def names_somebody(self, text: Any, people: "Iterable[Any]") -> bool:
        """Does ``text`` carry a name of one of these people WRITTEN as a name, with its capital: «vitória»
        is a word, «Vitória» may be her?"""
        names = self.name_words(people, first_only=False)
        return any(w[0].isupper() and self._folded(w) in names for w in _LETTERS.findall(_text(text)))

    # ── when to leave the room alone ─────────────────────────────────────────────────────────────
    def settles(self, text: Any) -> bool:
        """Is this one side closing an arrangement with somebody?"""
        return self._words.settles.match(self._folded(text)) is not None

    def is_sad(self, text: Any) -> bool:
        """Does this text tell of a death, or of somebody gravely ill?"""
        return self._words.sad.search(self._flat(text)) is not None

    def chose_silence(self, text: Any) -> bool:
        """Did a model choose to say nothing: an empty text, one of the ``silence`` words alone, that word in
        brackets anywhere, or nothing but some other mark of its own in brackets?"""
        folded = self._folded(text).strip()
        if not folded or self._silence_mark.search(folded) or self._silence_alone.fullmatch(folded):
            return True
        words = [m.span() for m in _WORD.finditer(folded)]
        first, last = (words[0][0], words[-1][1]) if words else (len(folded), 0)
        return any(m.start() < first and last < m.end() for m in _BRACKETED.finditer(folded))

    # ── the request to stop ──────────────────────────────────────────────────────────────────────
    def _bot_names(self, names: "Iterable[Any]") -> "list[str]":
        """What the bot answers to, folded, the longest first."""
        known = {" ".join(_WORD.findall(self._folded(n))) for n in (*names, *self._bot_words)}
        return sorted(known - {""}, key=lambda n: (-len(n), n))

    def _clauses(self, text: Any, names: "Iterable[Any]") -> "tuple[list[str], bool]":
        """The folded clauses of ``text`` without the courtesies and the bot's name AROUND them, and whether
        that name was there. In the middle of a clause («o robô caiu») it calls nobody."""
        phrases = [(tuple(n.split(" ")), True) for n in self._bot_names(names)]
        phrases += [(p, False) for p in self._polite]
        called, out = False, []
        for raw in _CLAUSE_END.split(self._folded(text)):
            said = raw.split()
            low, high = 0, len(said)
            while low < high:
                found = self._around(said, low, high, phrases)
                if found is None:
                    break
                size, is_bot, at_start = found
                called = called or is_bot
                low, high = (low + size, high) if at_start else (low, high - size)
            if low < high:
                out.append(" ".join(said[low:high]))
        return out, called

    @staticmethod
    def _around(said: "list[str]", low: int, high: int,
                phrases: "list[tuple[tuple[str, ...], bool]]") -> "tuple[int, bool, bool] | None":
        """The courtesy or name that opens ``said[low:high]``, or else the longest one that closes it: how
        many words it has, whether it is the bot's name, and whether it was at the start."""
        for phrase, is_bot in phrases:
            size = len(phrase)
            if low + size <= high and tuple(said[low:low + size]) == phrase:
                return size, is_bot, True
        if _AT_SOMEBODY.fullmatch(said[low]):
            return 1, False, True
        ends = [(len(phrase), is_bot) for phrase, is_bot in phrases
                if low + len(phrase) <= high and tuple(said[high - len(phrase):high]) == phrase]
        if _AT_SOMEBODY.fullmatch(said[high - 1]):
            ends.append((1, False))
        return None if not ends else (*max(ends), False)

    def may_ask_to_stop(self, text: Any) -> bool:
        """Is the line worth looking up what the persona answers to? Never the answer itself."""
        return self._words.stop_hint.search(self._folded(text)) is not None

    def says_stop(self, text: Any, names: "Iterable[Any]" = ()) -> bool:
        """Does the line carry a request to stop, to WHOEVER it is? Such a line is never the cue to speak: it
        is either for the bot or between two people."""
        clauses, _ = self._clauses(text, names)
        return (any(self._words.stop.match(c) for c in clauses)
                or bool(clauses) and all(c in self._words.stop_alone for c in clauses))

    def asks_to_hush(self, text: Any, *, names: "Iterable[Any]" = (), addressed: bool = False,
                     after_bot: bool = False) -> bool:
        """Is this a member asking the BOT to stop butting in? Only when it is the bot that is spoken to: the
        line names it (``names``, the room persona's, or what any bot is called), mentions it or answers one
        of its messages (``addressed``), or follows a line of its own (``after_bot``, which is enough only for
        a request that is clear on its own). A request the lists do not know is not one."""
        names = tuple(names)
        clauses, called = self._clauses(text, names)
        words = self._words
        if any(words.stop.match(c) for c in clauses):
            return bool(called or addressed or after_bot)
        if not (called or addressed) or self._tells_of_the_bot(self._folded(text), names):
            return False
        last = len(clauses) - 1
        return any((c in words.stop_alone or words.stop_when_told.fullmatch(c) is not None)
                   and not (i > 0 and words.stop_only_first.match(c) is not None)
                   and not (c in words.stop_alone_last and i != last)
                   for i, c in enumerate(clauses))

    def _tells_of_the_bot(self, folded: str, names: "Iterable[Any]") -> bool:
        """Does the line say something ABOUT the bot (its name, then ``tells``, with no pause between)?"""
        answers_to = self._bot_names(names)
        for m in self._words.tells.finditer(folded):
            for name in answers_to:
                before = m.start() - len(name)
                if before >= 0 and folded.startswith(name, before) \
                        and _WORD.match(folded, max(before - 1, 0), before) is None:
                    return True
        return False
