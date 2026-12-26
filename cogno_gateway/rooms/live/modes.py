"""
cogno_gateway.rooms.live.modes — is there a reason to speak in a room where nobody called, and which one.

Two FACES of a room's persona may speak unasked, each behind its own switch (:class:`Faces`):

* **answering** — it answers a question said to the room (:data:`MODE_QUESTION`) and comments on a lively
  conversation (:data:`MODE_COMMENT`);
* **asking** — it asks something in a lively conversation (:data:`MODE_ASK`), picks up a question nobody
  answered (:data:`MODE_OPEN_QUESTION`), and goes on ONCE with whoever answered a question it had asked
  (:data:`MODE_FOLLOW_UP`).

:func:`engage_mode` picks one of the five, or ``None``. It is pure: the lines, the text, the time and the
room's mark come in. Everything it cannot tell (a line with no time, a clock that disagrees, a mark that
could not be read) picks nothing.

**Once per conversation.** Whatever the bot already said in the room closes the three modes that OPEN a
subject. The room's *spoke mark* is what remembers it after the line left the buffer: the id of the line the
bot last said on its own, or a value no line has, which is what the line of a :data:`MODE_FOLLOW_UP` leaves.
What the bot said is never a conversation it can join, nor a question it can pick up, and it goes on only
with its own question: the courtesy that ends an answer somebody asked for continues nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Optional, Sequence

from cogno_gateway.rooms._numbers import finite
from cogno_gateway.rooms.buffer import RoomLine
from cogno_gateway.rooms.live.limits import LiveLimits
from cogno_gateway.rooms.live.reader import LineReader

__all__ = [
    "ELIGIBLE",
    "Faces",
    "LINE_REASONS",
    "MODES",
    "MODE_ASK",
    "MODE_COMMENT",
    "MODE_FOLLOW_UP",
    "MODE_OPEN_QUESTION",
    "MODE_QUESTION",
    "NO_REPEAT_MODES",
    "REASON_MENTIONS_SOMEONE",
    "REASON_OFF",
    "REASON_REPLIES_TO_MEMBER",
    "REASON_TOO_SHORT",
    "bot_spoke_lately",
    "clock_agrees",
    "engage_mode",
    "line_reason",
    "sad_news",
]

MODE_QUESTION = "question"
MODE_COMMENT = "comment"
MODE_FOLLOW_UP = "follow_up"
MODE_ASK = "ask"
MODE_OPEN_QUESTION = "open_question"
#: Every mode there is: a caller and a log never spell another word.
MODES = frozenset({MODE_QUESTION, MODE_COMMENT, MODE_FOLLOW_UP, MODE_ASK, MODE_OPEN_QUESTION})
#: The modes whose text may not say again what the bot already said. The other two answer a member, and the
#: right answer to a question that came back is the same one.
NO_REPEAT_MODES = frozenset({MODE_COMMENT, MODE_ASK, MODE_FOLLOW_UP})

ELIGIBLE = "eligible"
REASON_OFF = "off"
REASON_TOO_SHORT = "too_short"
REASON_MENTIONS_SOMEONE = "mentions_someone"
REASON_REPLIES_TO_MEMBER = "replies_to_member"
#: What :func:`line_reason` may answer.
LINE_REASONS = frozenset(
    {ELIGIBLE, REASON_OFF, REASON_TOO_SHORT, REASON_MENTIONS_SOMEONE, REASON_REPLIES_TO_MEMBER})


@dataclass(frozen=True)
class Faces:
    """Which of the two faces a room's persona has on. Only the literal ``True`` is on, and what the host
    could not read is not one."""

    answering: bool
    asking: bool

    def __post_init__(self) -> None:
        object.__setattr__(self, "answering", self.answering is True)
        object.__setattr__(self, "asking", self.asking is True)

    @property
    def any(self) -> bool:
        """Is there a face to speak with at all?"""
        return self.answering or self.asking


def line_reason(text: Any, *, faces: Faces, mentions_someone: bool, replies_to_member: bool,
                limits: LiveLimits) -> str:
    """May this line even be CONSIDERED? :data:`ELIGIBLE`, or the first of :data:`LINE_REASONS` it met: no
    face is on, the text is short, it @-mentions somebody, it answers another member. A line somebody else is
    being told is not loose talk; only the literal ``False`` says it is not one of those two."""
    if not faces.any:
        return REASON_OFF
    if len(str(text or "").strip()) < limits.min_chars:
        return REASON_TOO_SHORT
    if mentions_someone is not False:
        return REASON_MENTIONS_SOMEONE
    if replies_to_member is not False:
        return REASON_REPLIES_TO_MEMBER
    return ELIGIBLE


# ── the time of a line ────────────────────────────────────────────────────────────────────────────
def _age(line: RoomLine, now: Any) -> "Optional[float]":
    at, today = finite(line.ts), finite(now)
    return None if at is None or today is None else today - at


def _lately(line: RoomLine, now: Any, window_s: float, *, unknown: bool) -> bool:
    """Is the line younger than ``window_s``? ``unknown`` answers for one whose age cannot be told: whatever
    keeps the bot quiet where it is asked."""
    age = _age(line, now)
    return unknown if age is None else age < window_s


def clock_agrees(lines: "Iterable[RoomLine]", now: Any, *, limits: LiveLimits) -> bool:
    """Do the times of these lines and the time it is NOW make sense together? Every one is a number, and none
    is further ahead than ``limits.clock_skew_s``. A clock that went back makes the past look recent, and the
    counts it starts would start again."""
    ages = [_age(line, now) for line in lines]
    return finite(now) is not None and all(a is not None and a >= -limits.clock_skew_s for a in ages)


# ── who said it ───────────────────────────────────────────────────────────────────────────────────
def _maybe_bots(line: RoomLine) -> bool:
    """A line that is the bot's, or that cannot be told from one: only the literal ``False`` is a member's."""
    return line.from_bot is not False


def _people(lines: "Iterable[RoomLine]") -> "set[str]":
    """The authors. A line with no author is not one more person."""
    return {str(ln.author_id or "") for ln in lines} - {""}


# ── the modes ─────────────────────────────────────────────────────────────────────────────────────
def _is_follow_up(lines: "Sequence[RoomLine]", now: Any, spoke: str, *, reader: LineReader,
                  limits: LiveLimits) -> bool:
    """Is the PREVIOUS line the question the bot asked on its own (the one the mark names), asked lately, and
    the ONLY thing it said lately? The thread is continued once: the line that continued it is never the one
    the mark names, and the last part says so again while both are recent."""
    if not lines or not spoke:
        return False
    last = lines[-1]
    if last.from_bot is not True or last.message_id != spoke or not reader.ends_in_question(last.text):
        return False
    if not _lately(last, now, limits.window_s, unknown=False):
        return False
    return sum(1 for ln in lines if _maybe_bots(ln) and _lately(ln, now, limits.window_s, unknown=True)) == 1


def _is_open_question(lines: "Sequence[RoomLine]", text: Any, now: Any, *, reader: LineReader,
                      limits: LiveLimits) -> bool:
    """Is the previous line a MEMBER's question that stayed in the air, old enough and not too old? The line
    that just came may itself be the answer: that is for whoever writes the turn's instruction."""
    if not lines or reader.is_question(text) or any(_maybe_bots(ln) for ln in lines):
        return False
    last = lines[-1]
    age = _age(last, now)
    return (reader.is_question(last.text) and age is not None
            and limits.open_question_from_s <= age <= limits.open_question_until_s)


def _is_lively(lines: "Sequence[RoomLine]", now: Any, *, reader: LineReader, limits: LiveLimits) -> bool:
    """Several lines of several people lately, none of the bot's anywhere in the buffer, and not two people
    settling something between them, each with a line that closes it."""
    if any(_maybe_bots(ln) for ln in lines):
        return False
    recent = [ln for ln in lines if _lately(ln, now, limits.window_s, unknown=False)]
    people = _people(recent)
    if len(recent) < limits.lively_lines or len(people) < limits.lively_people:
        return False
    settled = _people(ln for ln in recent if reader.settles(ln.text))
    return not (len(people) == 2 and settled == people)


def engage_mode(lines: "Optional[Sequence[RoomLine]]", text: Any, now: Any, *, faces: Faces,
                reader: LineReader, limits: LiveLimits, spoke: "Optional[str]",
                attempt: int = 1) -> "Optional[str]":
    """Which of :data:`MODES` fits this member line, or ``None``, which is silence.

    ``lines`` are the room's, oldest first and without this one. ``spoke`` is the room's mark: ``""`` when the
    bot has not spoken lately, and ``None`` when nobody can tell, which picks nothing. Tried in order:

    * a question to the room, with the answering face on. It does not ask for the mark;
    * the answer to the bot's own question, with the asking face on: the mark must NAME that question;
    * from here on a mark, whatever it says, is a no;
    * a member's question left in the air, with the asking face on;
    * a lively conversation. With one face on it is that face's mode; with both they take turns by
      ``attempt``, the number this turn has in the day: an odd one asks and an even one comments."""
    lines = list(lines or ())
    if spoke is None or not clock_agrees(lines, now, limits=limits):
        return None
    if faces.answering and reader.is_question(text):
        return MODE_QUESTION
    if faces.asking and _is_follow_up(lines, now, spoke, reader=reader, limits=limits):
        return MODE_FOLLOW_UP
    if spoke:
        return None
    if faces.asking and _is_open_question(lines, text, now, reader=reader, limits=limits):
        return MODE_OPEN_QUESTION
    if not faces.any or not _is_lively(lines, now, reader=reader, limits=limits):
        return None
    if faces.answering and faces.asking:
        return MODE_ASK if int(attempt) % 2 == 1 else MODE_COMMENT
    return MODE_COMMENT if faces.answering else MODE_ASK


# ── what keeps every face quiet ───────────────────────────────────────────────────────────────────
def sad_news(lines: "Iterable[RoomLine]", text: Any, now: Any, *, reader: LineReader,
             limits: LiveLimits) -> bool:
    """Does this text, or a member's line of the last ``limits.sad_s``, tell sad news? A line whose time
    cannot be told counts."""
    return reader.is_sad(text) or any(
        reader.is_sad(ln.text) for ln in lines
        if ln.from_bot is not True and _lately(ln, now, limits.sad_s, unknown=True))


def bot_spoke_lately(lines: "Iterable[RoomLine]", now: Any, *, limits: LiveLimits) -> bool:
    """Is one of the bot's lines among those of the last ``limits.window_s``? It is asked to know whom a
    request to stop is for, so what cannot be told is ``True``."""
    return any(_maybe_bots(ln) and _lately(ln, now, limits.window_s, unknown=True) for ln in lines)
