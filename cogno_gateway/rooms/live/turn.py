"""
cogno_gateway.rooms.live.turn — a turn in a group room that NOBODY asked for, from the member's line to the
send.

**Silence is the answer to every doubt.** Nobody called, so nobody is waiting: a setting, a store, a clock, a
name or a history that cannot be read ends in silence, and so does everything that raises.
:meth:`Unasked.speak` never raises (a cancelled task still is cancelled); it returns an :class:`Outcome` that
says either the mode it spoke in or why it did not, one word out of :data:`REASONS`.

**What a member writes can only make it quieter.** A line is one input of the decision, after the switches the
host read and before the counts of the room, and nothing in a line changes either: a mention, a reply, a
forwarded text or a display name that looks like the bot's opens no room, starts no count again and turns no
brake off. An answer to the question the bot itself had just asked does not wait for the interval, once.

**The steps, each dearer than the one before it:**

1. the deployment's switch, then the room: registered, open, and with its own switch on;
2. the faces of the room's persona (:class:`~cogno_gateway.rooms.live.modes.Faces`), and the quiet hours;
3. the line: long enough, and nobody else's;
4. the marks of the room: the team is not writing, nobody asked for silence, and what the bot last said;
5. the room's lines: their times make sense, none tells sad news, and this one calls nobody by name;
6. a mode fits (:func:`~cogno_gateway.rooms.live.modes.engage_mode`);
7. a slot: the interval, the day, the hour. From here on an attempt was spent;
8. the host's turn, for at most ``turn_limit_s``;
9. what came back can be said: the turn completed, the bot's own mention in it is the persona's name, the text
   is not empty and stops at its first question, it names nobody unless it answers a question, it repeats
   nothing, and meanwhile the bot said nothing else.
   Then the word is claimed; nobody of the team wrote meanwhile, nobody asked for silence and nobody told
   sad news; and then it is sent.

:meth:`Unasked.hear` is the other half: call it for EVERY line of a known member, before anything else is done
with it. It is what leaves the marks step 4 reads, in a room whose own switch is off too.

**What stays the host's:** who may call the persona (:func:`~cogno_gateway.groups.door.author_marks_allow`)
and which authors are bots, both settled before a line gets here; the room's spend
(:func:`~cogno_gateway.groups.door.room_spend_allows`, with the share of a turn nobody called), and the lock
its turns run under, inside ``run``; the instruction of each mode, and every word a person reads.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from operator import attrgetter
from typing import Any, Awaitable, Callable, Iterable, Optional, Sequence, TypeVar

from cogno_gateway.groups.door import GroupTurn, engage_session_id, room_is_open, triggered
from cogno_gateway.rooms._numbers import finite
from cogno_gateway.rooms.buffer import RoomBuffer, RoomLine, bot_message_id
from cogno_gateway.rooms.helpers import record_bot_send, strip_speaker_label
from cogno_gateway.rooms.history import HistoryReadLimits, KeepingRoomBuffer, read_room_history
from cogno_gateway.rooms.keys import RoomKeyError, channel_name, id_text
from cogno_gateway.rooms.live.brakes import (
    SLOT_DAILY_CAP,
    SLOT_GRANTED,
    SLOT_HOURLY_CAP,
    SLOT_INTERVAL,
    SPEECH_CLAIMED,
    SPEECH_TAKEN,
    STORE_DOWN,
    Brakes,
    Where,
)
from cogno_gateway.rooms.live.limits import DAY_S
from cogno_gateway.rooms.live.modes import (
    ELIGIBLE,
    MODE_FOLLOW_UP,
    MODE_QUESTION,
    MODES,
    NO_REPEAT_MODES,
    REASON_MENTIONS_SOMEONE,
    REASON_OFF,
    REASON_REPLIES_TO_MEMBER,
    REASON_TOO_SHORT,
    Faces,
    bot_spoke_lately,
    clock_agrees,
    engage_mode,
    line_reason,
    sad_news,
)
from cogno_gateway.rooms.live.reader import LineReader, up_to_first_question
from cogno_gateway.rooms.mentions import carries_own_mention, own_mention_as_name
from cogno_gateway.types import MessageKind

__all__ = ["Heard", "NO_STOP", "OTHER_STOP", "Outcome", "REASONS", "Unasked"]

log = logging.getLogger(__name__)
T = TypeVar("T")

# Why it stayed quiet, beside the reasons of a line (``modes``) and of a slot (``brakes``).
REASON_UNKNOWN_ROOM = "unknown_room"                #: no such room for this tenant
REASON_ROOM_CLOSED = "room_closed"                  #: registered, and not open
REASON_SETTINGS_UNREADABLE = "settings_unreadable"  #: a switch, the faces or the quiet hours did not answer
REASON_NOT_TEXT = "not_text"                        #: not a text message
REASON_AUTHOR_IS_BOT = "author_is_bot"              #: another bot wrote it, or nobody can say who did
REASON_CALLS_THE_BOT = "calls_the_bot"              #: somebody called: the called turn answers
REASON_QUIET_HOURS = "quiet_hours"
REASON_TEAM_ACTIVE = "team_active"
REASON_HUSHED = "hushed"
REASON_SAD_NEWS = "sad_news"
REASON_ROOM_UNREADABLE = "room_unreadable"          #: the room's buffer did not answer
REASON_CLOCK = "clock_doubtful"                     #: a time that is no number, or one that went back
REASON_NAMES_UNREADABLE = "names_unreadable"        #: what the persona answers to did not come
REASON_CALLS_ANOTHER = "calls_another"
REASON_NO_MODE = "no_mode"
REASON_TURN_FAILED = "turn_failed"
REASON_TURN_TIMEOUT = "turn_timeout"
REASON_NOT_SAYABLE = "turn_not_sayable"             #: the turn stopped in a way that is not said aloud
REASON_EMPTY = "empty"
REASON_CHOSE_SILENCE = "chose_silence"              #: the model said that it says nothing
REASON_NAMES = "names_somebody"
REASON_HISTORY_UNREADABLE = "history_unreadable"    #: the older conversation, or whether it repeats the bot
REASON_REPEAT = "repeats_the_bot"
REASON_BOT_SPOKE = "bot_spoke_meanwhile"
REASON_SEND_FAILED = "send_failed"
REASON_FAILED = "failed"                            #: anything else that raised

#: Every reason an :class:`Outcome` may give.
REASONS = frozenset({
    REASON_OFF, REASON_UNKNOWN_ROOM, REASON_ROOM_CLOSED, REASON_SETTINGS_UNREADABLE, REASON_NOT_TEXT,
    REASON_AUTHOR_IS_BOT, REASON_CALLS_THE_BOT, REASON_QUIET_HOURS, REASON_TOO_SHORT,
    REASON_MENTIONS_SOMEONE, REASON_REPLIES_TO_MEMBER, STORE_DOWN, REASON_TEAM_ACTIVE, REASON_HUSHED,
    REASON_SAD_NEWS, REASON_ROOM_UNREADABLE, REASON_CLOCK, REASON_NAMES_UNREADABLE, REASON_CALLS_ANOTHER,
    REASON_NO_MODE, SLOT_INTERVAL, SLOT_DAILY_CAP, SLOT_HOURLY_CAP, REASON_TURN_FAILED, REASON_TURN_TIMEOUT,
    REASON_NOT_SAYABLE, REASON_EMPTY, REASON_CHOSE_SILENCE, REASON_NAMES, REASON_HISTORY_UNREADABLE,
    REASON_REPEAT, REASON_BOT_SPOKE, REASON_SEND_FAILED, REASON_FAILED})
#: The two a room meets at every line and that say nothing went wrong: they leave no line in the log.
_UNLOGGED = frozenset({REASON_OFF, REASON_NOT_TEXT})

#: ``Outcome.stop`` when no turn was refused for how it stopped, and when it stopped in a way the host did not
#: list in ``known_stops``.
NO_STOP = "none"
OTHER_STOP = "other"

#: An «@name» in the text: how a channel that gives no mentioned ids shows that a line is for somebody. An
#: e-mail address is not one.
_AT_NAME = re.compile(r"(?<![\w@.])@\w")
_SAYS_SOMETHING = re.compile(r"\w")
#: What a turn that raised returns, which no turn of a host's can.
_NO_REPLY = object()


@dataclass(frozen=True)
class Outcome:
    """What became of one line nobody called the bot with: ``mode`` when it spoke, ``reason`` when it did not,
    and never both. True only when it spoke.

    ``stop`` is how a turn that was not said had stopped, a word of the host's own list. ``reply`` and
    ``sent`` are what the turn and the channel returned when it spoke, for a host that links the two. Neither
    is in the ``repr``."""

    mode: str = ""
    reason: str = ""
    stop: str = NO_STOP
    reply: Any = field(default=None, repr=False, compare=False)
    sent: Any = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not (self.mode in MODES and not self.reason or not self.mode and self.reason in REASONS):
            raise ValueError("an outcome is one mode or one reason, out of the closed lists")

    @property
    def spoke(self) -> bool:
        return bool(self.mode)

    def __bool__(self) -> bool:
        return self.spoke


@dataclass(frozen=True)
class Heard:
    """What one line left in the room. ``None``: it says nothing of the kind. ``True``: the store holds the
    mark. ``False``: the store did not take it, and only this process knows, until it reads a brake again and
    the store answers (:mod:`~cogno_gateway.rooms.live.brakes` says what stays open until then)."""

    team: "Optional[bool]" = None
    sad: "Optional[bool]" = None
    hush: "Optional[bool]" = None


class _Quiet(Exception):
    """The way out of every step. It carries the outcome, whose words are from closed lists, and no text."""

    def __init__(self, reason: str, stop: str = NO_STOP) -> None:
        super().__init__()
        self.outcome = Outcome(reason=reason, stop=stop)


@dataclass(frozen=True)
class _Plan:
    """What the steps before the turn settled."""

    where: Where
    mode: str
    now: float
    spoke: str
    turn: GroupTurn
    session_id: str
    lines: "tuple[RoomLine, ...]"


def _failed(op: str, error: str) -> None:
    log.warning("event=group_engage_step_failed op=%s error=%s", op, error)


def _told(op: str, reason: str, ask: "Callable[..., T]", *args: Any) -> T:
    """What one of the host's functions said; one that raises is ``reason``."""
    try:
        return ask(*args)
    except Exception as exc:  # noqa: BLE001 — nobody asked: a doubt is silence
        _failed(op, type(exc).__name__)
    raise _Quiet(reason)


async def _step(op: str, reason: str, ask: "Callable[..., Awaitable[T]]", *args: Any, **kwargs: Any) -> T:
    """The same of one that is awaited."""
    try:
        return await ask(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 — see above
        _failed(op, type(exc).__name__)
    raise _Quiet(reason)


class Unasked:
    """The turns nobody asks for, over every room of a deployment. Each argument is the host's:

    * ``brakes``, ``buffer``, ``reader`` — the room's marks (with their limits), its lines, and the language;
    * ``faces(tenant_id, persona_id)`` — which :class:`~cogno_gateway.rooms.live.modes.Faces` the persona has
      on. A blank ``persona_id`` is a room with none of its own;
    * ``bot_names(tenant_id, persona_id)`` — what the persona answers to and what a transcript calls it;
    * ``session_prefix(tenant_id, channel, room)`` — what every session of the room starts with, which is what
      its cap is summed over;
    * ``quiet_hours(tenant_id, channel, room, now)`` — is this an hour to be quiet in, by the clock of whoever
      lives there? Only the literal ``False`` is no. ``None`` says that there are no such hours;
    * ``history`` and ``row`` — how much of a room's older conversation a turn reads, for a buffer that keeps
      one (:func:`~cogno_gateway.rooms.history.read_room_history`); ``None`` for a host with no long store;
    * ``repeats(text, bot_lines)`` — does the text say again what one of these lines said
      (:func:`~cogno_gateway.rooms.history.repeats_a_bot_line`)? Only the literal ``False`` is no;
    * ``sayable_stops`` — how a turn stops when its reply is meant to be read. Any other way is silence, and
      ``known_stops`` are those of them the log may name;
    * ``bot_label`` — how the bot's own line is signed in the room's buffer;
    * ``own_name(tenant_id, persona_id)`` — the ONE name the persona goes by in the room, as a sentence may
      carry it. It takes the place of the bot's own mention in what a turn wrote, by
      :func:`~cogno_gateway.rooms.mentions.own_mention_as_name`, and is asked for only when the text has one.
      With no reader, or a blank answer, the mention goes;
    * ``split_trailer(text)`` — ``(text, trailer)`` for a host that ends a reply with a line of its own, which
      is kept when the text is cut at its first question."""

    def __init__(self, *, brakes: Brakes, buffer: "Optional[RoomBuffer]", reader: LineReader,
                 faces: "Callable[[str, str], Awaitable[Faces]]",
                 bot_names: "Callable[[str, str], Awaitable[Iterable[str]]]",
                 session_prefix: "Callable[[str, str, str], str]",
                 quiet_hours: "Optional[Callable[[str, str, str, float], bool]]",
                 history: "Optional[HistoryReadLimits]", row: "Optional[Callable[[RoomLine], str]]",
                 repeats: "Callable[[str, Sequence[RoomLine]], bool]", sayable_stops: "Iterable[str]",
                 known_stops: "Iterable[str]", bot_label: str,
                 split_trailer: "Optional[Callable[[str], tuple[str, str]]]" = None,
                 own_name: "Optional[Callable[[str, str], Awaitable[str]]]" = None,
                 clock: "Callable[[], float]" = time.time) -> None:
        if isinstance(sayable_stops, str) or isinstance(known_stops, str):
            raise ValueError("the stops must be collections of words, not one string")
        if history is not None and row is None:
            raise ValueError("a history needs the row it is drawn with")
        self._brakes, self._buffer, self._reader, self._limits = brakes, buffer, reader, brakes.limits
        self._faces, self._bot_names, self._session_prefix = faces, bot_names, session_prefix
        self._quiet_hours, self._history, self._row, self._repeats = quiet_hours, history, row, repeats
        self._sayable, self._known_stops = frozenset(sayable_stops), frozenset(known_stops)
        self._bot_label, self._split_trailer, self._clock = bot_label, split_trailer, clock
        self._own_name = own_name

    # ── the marks a line leaves ──────────────────────────────────────────────────────────────────
    async def hear(self, *, tenant_id: str, group: Any, msg: Any, line: RoomLine, enabled: bool,
                   team: bool) -> Heard:
        """Leave the marks of one line of a KNOWN member, whether or not it calls the bot: somebody of the
        team wrote (``team``, by the host's own roles; anything but the literal ``False`` is yes), it tells
        sad news, it asks the bot to stop. Nothing is said about any of them. Never raises.

        With ``enabled`` anything but the literal ``True``, or for a room that is not this tenant's, nothing
        is read or written."""
        if enabled is not True:
            return Heard()
        try:
            where = self._room(tenant_id, group, msg)
        except Exception as exc:  # noqa: BLE001 — the row cannot be read, and the ids of the line can
            _failed("room", type(exc).__name__)
            where = self._ids(tenant_id, msg)
        if where is None:
            return Heard()
        kept_team = await self._brakes.note_team(where) if team is not False else None
        kept_sad = kept_hush = None
        try:
            if self._reader.is_sad(line.text):
                kept_sad = await self._brakes.note_sad(where)
            if getattr(msg, "kind", None) == MessageKind.TEXT and self._reader.may_ask_to_stop(line.text) \
                    and await self._asks_to_hush(where, group, msg, line):
                kept_hush = await self._brakes.note_hush(where)
                if kept_hush:
                    log.info("event=group_engage_hushed")
        except Exception as exc:  # noqa: BLE001 — a line nobody could read may have been a request
            _failed("hear", type(exc).__name__)
            kept_hush = await self._brakes.note_hush(where)
        return Heard(team=kept_team, sad=kept_sad, hush=kept_hush)

    async def _asks_to_hush(self, where: Where, group: Any, msg: Any, line: RoomLine) -> bool:
        """Is this line asking THE BOT to stop? Whether it was for the bot is a question some reads answer,
        and one that fails says yes: a request that was heard by mistake costs a quiet day, and one that was
        missed is a bot that goes on after it was told to stop."""
        names: "tuple[str, ...]" = ()
        doubt = False
        try:
            names = await self._names(where, group)
        except _Quiet:
            doubt = True
        quoted = id_text(getattr(msg, "reply_to_message_id", ""))
        addressed = doubt or triggered(group, msg) or getattr(msg, "reply_to_bot", False) is not False
        after_bot = False
        try:
            if not addressed and quoted:
                addressed = await self._quotes_the_bot(where, quoted)
            elif not addressed and not self._marks_somebody(msg, line.text):
                after_bot = bot_spoke_lately(await self._lines(where), self._time(), limits=self._limits)
        except _Quiet:
            addressed = True
        return self._reader.asks_to_hush(line.text, names=names, addressed=addressed, after_bot=after_bot)

    # ── the turn ─────────────────────────────────────────────────────────────────────────────────
    async def speak(self, *, tenant_id: str, group: Any, msg: Any, line: RoomLine, enabled: bool,
                    run: "Callable[[GroupTurn, str], Awaitable[Any]]",
                    say: "Callable[[str], Awaitable[Any]]") -> Outcome:
        """Offer one line that did not call the bot to the room's persona. Never raises.

        ``enabled`` is the deployment's switch for this tenant, already read; only the literal ``True`` is on.
        ``group`` is the room's row, and ``None``, or the row of another room or tenant, is no room. ``line``
        is the message as the buffer keeps it, its author a known member who may call the persona.

        ``run(turn, session_id)`` runs the host's turn and returns its reply (``reply``, ``stop_reason`` and
        ``persona_id`` are read from it), and ``say(text)`` sends ONE text to the room and returns the
        channel's :class:`~cogno_gateway.types.SendResult`. Neither is called before the steps above it said
        yes."""
        try:
            plan = await self._plan(tenant_id=tenant_id, group=group, msg=msg, line=line, enabled=enabled)
            reply = await self._reply(plan, run)
            text = await self._sayable_text(plan, reply, line)
            outcome = await self._send(plan, reply, text, msg, line, say)
        except _Quiet as quiet:
            outcome = quiet.outcome
        except Exception as exc:  # noqa: BLE001 — nobody asked: a failure here is silence
            _failed("speak", type(exc).__name__)
            outcome = Outcome(reason=REASON_FAILED)
        if outcome:
            log.info("event=group_engage_spoke mode=%s", outcome.mode)
        elif outcome.reason not in _UNLOGGED:
            log.info("event=group_engage_silent reason=%s stop=%s", outcome.reason, outcome.stop)
        return outcome

    # ── steps 1 to 7 ─────────────────────────────────────────────────────────────────────────────
    async def _plan(self, *, tenant_id: str, group: Any, msg: Any, line: RoomLine, enabled: bool) -> _Plan:
        if enabled is not True:
            raise _Quiet(REASON_OFF)
        where = self._switches(tenant_id, group, msg)
        text = line.text
        if getattr(msg, "kind", None) != MessageKind.TEXT or not isinstance(text, str) or not text:
            raise _Quiet(REASON_NOT_TEXT)
        if getattr(msg, "author_is_bot", None) is not False:
            raise _Quiet(REASON_AUTHOR_IS_BOT)
        if triggered(group, msg):
            raise _Quiet(REASON_CALLS_THE_BOT)

        faces = await _step("faces", REASON_SETTINGS_UNREADABLE, self._faces, where[0], group.persona_id)
        if not isinstance(faces, Faces):
            _failed("faces", type(faces).__name__)
            raise _Quiet(REASON_SETTINGS_UNREADABLE)
        if not faces.any:
            raise _Quiet(REASON_OFF)
        now = self._time()
        self._ask_the_hour(where, now)

        self._must_be_worth_it(text, faces, self._marks_somebody(msg, text))
        quoted = id_text(getattr(msg, "reply_to_message_id", ""))
        if quoted and getattr(msg, "reply_to_bot", False) is not True \
                and not await self._quotes_the_bot(where, quoted):
            raise _Quiet(REASON_REPLIES_TO_MEMBER)

        self._must_be_off(await self._brakes.team_active(where), REASON_TEAM_ACTIVE)
        # The line itself, too: a request to stop is never the cue to speak, whoever it was for.
        if self._reader.says_stop(text):
            raise _Quiet(REASON_HUSHED)
        self._must_be_off(await self._brakes.hushed(where), REASON_HUSHED)
        spoke = await self._brakes.spoke(where)
        if spoke is None:
            raise _Quiet(STORE_DOWN)

        lines = [ln for ln in await self._lines(where) if ln.message_id != id_text(line.message_id)]
        if not clock_agrees([*lines, line], now, limits=self._limits):
            raise _Quiet(REASON_CLOCK)
        if sad_news(lines, text, now, reader=self._reader, limits=self._limits):
            raise _Quiet(REASON_SAD_NEWS)
        self._must_be_off(await self._brakes.sad(where), REASON_SAD_NEWS)
        others = [ln.author_label for ln in lines if not ln.from_bot and ln.author_id != line.author_id]
        if self._reader.calls_another(text, others) and self._reader.calls_another(
                text, others, await self._names(where, group)):
            raise _Quiet(REASON_CALLS_ANOTHER)

        # Whatever ELSE the bot sent here lately (an answer, a notice) closes the opening modes as the mark
        # does, and names no line to go on from.
        mark = spoke or await self._sent_lately(where)
        mode = engage_mode(lines, text, now, faces=faces, reader=self._reader, limits=self._limits,
                           spoke=mark)
        if mode is None:
            raise _Quiet(REASON_NO_MODE)
        prefix = self._session_prefix(*where)
        session_id = engage_session_id(prefix, line.author_id)
        slot, attempt = await self._brakes.take_slot(where, follow_up=mode == MODE_FOLLOW_UP)
        if slot != SLOT_GRANTED:
            raise _Quiet(slot)
        mode = engage_mode(lines, text, now, faces=faces, reader=self._reader, limits=self._limits,
                           spoke=mark, attempt=attempt) or mode
        older = await self._older_lines(where, group, before=min(ln.ts for ln in (line, *lines)))
        turn = GroupTurn(room=where[2], persona_id=group.persona_id, session_prefix=prefix, group=group,
                         room_lines=tuple(lines), author_label=line.author_label, mode=mode,
                         history=tuple(older))
        return _Plan(where=where, mode=mode, now=now, spoke=spoke, turn=turn, session_id=session_id,
                     lines=tuple(lines))

    @staticmethod
    def _ids(tenant_id: Any, msg: Any) -> "Optional[Where]":
        """The room this message is in; ``None`` when an id of it is missing."""
        try:
            where = (id_text(tenant_id), id_text(getattr(msg, "channel", "")),
                     id_text(getattr(msg, "conversation_id", "")))
        except RoomKeyError:
            return None
        return where if all(part.strip() for part in where) else None

    def _room(self, tenant_id: Any, group: Any, msg: Any) -> "Optional[Where]":
        """The same, when ``group`` is that room's row and that tenant's; else ``None``."""
        where = self._ids(tenant_id, msg)
        if where is None or group is None or (group.tenant_id, group.group_id) != (where[0], where[2]):
            return None
        return where

    def _switches(self, tenant_id: Any, group: Any, msg: Any) -> Where:
        where = _told("room", REASON_SETTINGS_UNREADABLE, self._room, tenant_id, group, msg)
        if where is None:
            raise _Quiet(REASON_UNKNOWN_ROOM)
        if not _told("room", REASON_SETTINGS_UNREADABLE, room_is_open, group):
            raise _Quiet(REASON_ROOM_CLOSED)
        if _told("room", REASON_SETTINGS_UNREADABLE, attrgetter("chatty"), group) is not True:
            raise _Quiet(REASON_OFF)
        return where

    def _time(self) -> float:
        now = finite(_told("clock", REASON_CLOCK, self._clock))
        if now is None:
            raise _Quiet(REASON_CLOCK)
        return now

    def _ask_the_hour(self, where: Where, now: float) -> None:
        if self._quiet_hours is not None and _told(
                "quiet_hours", REASON_SETTINGS_UNREADABLE, self._quiet_hours, *where, now) is not False:
            raise _Quiet(REASON_QUIET_HOURS)

    def _must_be_worth_it(self, said: str, faces: Faces, marks_somebody: bool) -> None:
        reason = line_reason(said, faces=faces, mentions_someone=marks_somebody, replies_to_member=False,
                             limits=self._limits)
        if reason != ELIGIBLE:
            raise _Quiet(reason)

    @staticmethod
    def _must_be_off(brake: "Optional[bool]", reason: str) -> None:
        if brake is None:
            raise _Quiet(STORE_DOWN)
        if brake:
            raise _Quiet(reason)

    @staticmethod
    def _marks_somebody(msg: Any, text: str) -> bool:
        return bool(getattr(msg, "mentioned_ids", ())) or _AT_NAME.search(text) is not None

    async def _names(self, where: Where, group: Any, persona_id: str = "") -> "tuple[str, ...]":
        names = await _step("names", REASON_NAMES_UNREADABLE, self._bot_names, where[0],
                            persona_id or group.persona_id)
        return (names,) if isinstance(names, str) else _told("names", REASON_NAMES_UNREADABLE, tuple, names)

    def _kept(self) -> RoomBuffer:
        """The room's buffer. For a host with none, what was said here is not known."""
        if self._buffer is None:
            raise _Quiet(REASON_ROOM_UNREADABLE)
        return self._buffer

    async def _lines(self, where: Where) -> "list[RoomLine]":
        return list(await _step("lines", REASON_ROOM_UNREADABLE, self._kept().recent, *where))

    async def _quotes_the_bot(self, where: Where, quoted: str) -> bool:
        """Is the quoted message one the bot sent here? By the room's memory of ids first, which outlives its
        lines. A member's line never counts, whatever its id says."""
        lines = await self._lines(where)
        if await _step("bot_ids", REASON_ROOM_UNREADABLE, self._kept().is_bot_message, *where, quoted):
            return True
        target = bot_message_id(quoted)
        return any(ln.from_bot is True and (ln.message_id == target or target in ln.bot_ids) for ln in lines)

    async def _sent_lately(self, where: Where) -> str:
        """A mark that names no line when the bot sent anything here in the last ``spoke_s``, else ``""``."""
        sent = await _step("bot_sent", REASON_ROOM_UNREADABLE, self._kept().bot_sent_within, *where,
                           self._limits.spoke_s)
        return "" if sent is False else "sent"

    async def _older_lines(self, where: Where, group: Any, *, before: float) -> "list[RoomLine]":
        if self._history is None or self._row is None:
            return []
        return await _step("older_lines", REASON_HISTORY_UNREADABLE, read_room_history, self._buffer,
                           tenant_id=where[0], channel=where[1], group_id=where[2],
                           keep_history=group.keep_history, before=before, limits=self._history,
                           row=self._row)

    # ── step 8 ───────────────────────────────────────────────────────────────────────────────────
    async def _reply(self, plan: _Plan, run: "Callable[[GroupTurn, str], Awaitable[Any]]") -> Any:
        """What the host's turn returned. One that does not end in ``turn_limit_s`` is cancelled and given
        ``cancel_grace_s`` to unwind, so that the room's lock is free when this returns; a cancellation of the
        caller cancels it the same way.

        ``asyncio.wait`` and not ``wait_for``: on Python 3.10 the second waits for a cancelled task with no
        bound, and may turn a cancellation of its caller into a timeout."""
        async def turn() -> Any:
            """Its failure is told here, so that a task left behind has none that asyncio would report."""
            try:
                return await run(plan.turn, plan.session_id)
            except Exception as exc:  # noqa: BLE001 — a turn nobody asked for fails in silence
                _failed("run", type(exc).__name__)
            return _NO_REPLY

        task = asyncio.ensure_future(turn())
        try:
            done, _ = await asyncio.wait({task}, timeout=self._limits.turn_limit_s)
            if not done:
                raise _Quiet(REASON_TURN_TIMEOUT)
            if task.cancelled():
                _failed("run", "CancelledError")
            if task.cancelled() or task.result() is _NO_REPLY:
                raise _Quiet(REASON_TURN_FAILED)
            return task.result()
        finally:
            if not task.done():
                task.cancel()
                await asyncio.wait({task}, timeout=self._limits.cancel_grace_s)

    # ── step 9 ───────────────────────────────────────────────────────────────────────────────────
    async def _sayable_text(self, plan: _Plan, reply: Any, line: RoomLine) -> str:
        """The text that may go out, or the reason why none does."""
        stop = getattr(reply, "stop_reason", None)
        if not isinstance(stop, str) or stop not in self._sayable:
            known = isinstance(stop, str) and stop in self._known_stops
            raise _Quiet(REASON_NOT_SAYABLE, str(stop) if known else OTHER_STOP)
        whole_text = getattr(reply, "reply", None)
        if not isinstance(whole_text, str) or _SAYS_SOMETHING.search(whole_text) is None:
            raise _Quiet(REASON_EMPTY)
        persona = getattr(reply, "persona_id", "")
        persona = persona if isinstance(persona, str) else ""
        names = await self._names(plan.where, plan.turn.group, persona)
        whole_text = await self._own_mention_named(plan.where, plan.turn.group, whole_text, persona)
        text = strip_speaker_label(whole_text, names, fold=self._reader.fold).strip()
        if self._reader.is_only_a_name(text, names):  # the label alone, and no line after it
            raise _Quiet(REASON_EMPTY)
        if self._reader.chose_silence(text):
            raise _Quiet(REASON_CHOSE_SILENCE)
        text, trailer = (text, "") if self._split_trailer is None else self._split_trailer(text)
        # ONE question, and nothing after it but the host's own last line.
        text = up_to_first_question(text).strip()
        if _SAYS_SOMETHING.search(text) is None:
            raise _Quiet(REASON_EMPTY)
        if trailer:
            text = f"{text}\n\n{trailer}"
        # The answer to a question may name who asked. Nobody asked for the others, so they name nobody.
        people = [ln.author_label for ln in (line, *plan.lines, *plan.turn.history) if not ln.from_bot]
        if plan.mode != MODE_QUESTION and self._reader.names_somebody(text, people):
            raise _Quiet(REASON_NAMES)
        if plan.mode in NO_REPEAT_MODES:
            await self._must_be_new(plan, text)
        return text

    async def _own_mention_named(self, where: Where, group: Any, text: str, persona_id: str) -> str:
        """The text with the bot's own mention as the name of who speaks. A name that could not be read is a
        doubt like any other: nothing is said."""
        own_ids = (str(getattr(group, "bot_lid", "") or ""),)
        if not carries_own_mention(text, own_ids):
            return text
        name = "" if self._own_name is None else await _step(
            "own_name", REASON_NAMES_UNREADABLE, self._own_name, where[0], persona_id or group.persona_id)
        return own_mention_as_name(text, own_ids, name if isinstance(name, str) else "")

    async def _must_be_new(self, plan: _Plan, text: str) -> None:
        said = await _step("bot_lines", REASON_HISTORY_UNREADABLE, self._bot_lines, plan)
        if _told("repeats", REASON_HISTORY_UNREADABLE, self._repeats, text,
                 [*said, *plan.lines]) is not False:
            raise _Quiet(REASON_REPEAT)

    async def _bot_lines(self, plan: _Plan) -> "list[RoomLine]":
        """What the bot said here before, out of the long store. A store that failed is not «nothing»: the
        answer decides whether something is said."""
        kept = self._buffer
        if self._history is None or not isinstance(kept, KeepingRoomBuffer) \
                or plan.turn.group.keep_history is not True or not kept.keeping():
            return []
        tenant_id, channel, room = plan.where
        before = self._time()
        return list(await kept.history.read_room(
            tenant_id, channel_name(channel), room, since=before - self._history.bot_days * DAY_S,
            before=before, limit=self._history.bot_lines, bot_only=True))

    async def _send(self, plan: _Plan, reply: Any, text: str, msg: Any, line: RoomLine,
                    say: "Callable[[str], Awaitable[Any]]") -> Outcome:
        where = plan.where
        now = self._time()
        if now < plan.now - self._limits.clock_skew_s:
            raise _Quiet(REASON_CLOCK)
        self._ask_the_hour(where, now)
        # A called turn may have answered the room while this one was thinking.
        seen = {ln.message_id for ln in plan.lines if ln.from_bot}
        if any(ln.from_bot and ln.message_id not in seen for ln in await self._lines(where)):
            raise _Quiet(REASON_BOT_SPOKE)
        claim = await self._brakes.claim_speech(where, before=plan.spoke)
        if claim != SPEECH_CLAIMED:
            raise _Quiet(REASON_BOT_SPOKE if claim == SPEECH_TAKEN else STORE_DOWN)
        # Written by the team, asked, or told, while this one was thinking.
        self._must_be_off(await self._brakes.team_active(where), REASON_TEAM_ACTIVE)
        self._must_be_off(await self._brakes.hushed(where), REASON_HUSHED)
        self._must_be_off(await self._brakes.sad(where), REASON_SAD_NEWS)
        sent = await _step("say", REASON_SEND_FAILED, say, text)
        if getattr(sent, "ok", False) is not True:
            raise _Quiet(REASON_SEND_FAILED)
        # It was said. What is left only remembers it, and cannot unsay it.
        try:
            await self._remember(plan, sent, text, msg, line)
        except Exception as exc:  # noqa: BLE001 — see above
            _failed("remember", type(exc).__name__)
        return Outcome(mode=plan.mode, reply=reply, sent=sent)

    async def _remember(self, plan: _Plan, sent: Any, text: str, msg: Any, line: RoomLine) -> None:
        """The bot's own line, so that whoever answers it is heard, and which line it was, so that an answer
        to its question is known for one. The line that already went on with a question is not named: the mark
        stays, and nothing goes on from it, however slowly the answers come."""
        await record_bot_send(self._buffer, *plan.where, sent=sent, text=text, bot_label=self._bot_label,
                              answered=line.author_id, in_reply_to=str(getattr(msg, "message_id", "") or ""),
                              clock=self._clock)
        ids = [i for i in (getattr(sent, "message_ids", None) or ()) if i]
        if ids and plan.mode != MODE_FOLLOW_UP:
            await self._brakes.name_line(plan.where, bot_message_id(ids[0]))
