"""
cogno_gateway.relay.handoff — a conversation goes to a person, on the channel it is already on.

When the agent cannot resolve something, the host opens a handoff between the contact and an attendant.
While it is open the host does not run a turn: :class:`HumanRelay` carries the messages.

* what the contact writes goes to the attendant, with the contact's name in front;
* what the attendant writes goes to the contact as it is;
* the attendant ends it with a word (:class:`RelayCommands`), and the contact goes back to the agent.

**One conversation at a time.** An attendant's chat with the bot is one window: with two contacts open in it,
an answer would reach the wrong one. So a second contact is QUEUED: their messages are kept, the agent stays
off, and when the attendant ends the first conversation the oldest one in line is opened, with what was
written meanwhile. Whether the attendant is free and the row that says so are ONE step of the store
(:meth:`HandoffStore.open`, :meth:`HandoffStore.promote`): two contacts arriving together are never both
opened. For the same reason nobody is on both sides: whoever attends, or is about to, is never the contact of
somebody else, and what they write has one place to go.

**When it was written decides who it was for.** The attendant knows whom they are writing to from the notice
that a conversation begins. What they wrote BEFORE it (a recording whose text was still being made when they
ended the last conversation, the ending word typed twice) was for somebody else, and is never carried into
the conversation that is open now. So :meth:`HumanRelay.relay` has to be told when a message ARRIVED, stamped
by the host when it received it and not when its text was ready, and it is compared with
:attr:`Handoff.announced_at`. One moment is out of reach: a message typed before the notice was read that
ARRIVES after the channel took it. What a contact writes is always their own, and goes to whoever attends
them.

**The notice has to have gone.** Only a notice the channel ACCEPTED begins a conversation. One that ended in
doubt may not have arrived, and an attendant who was not told would write to a contact they do not know is
there. So until a notice is accepted nothing is carried, in either direction: what the contact writes is kept,
as it is in line, and what the attendant writes is ``late``. The notice is said again, once a minute at most,
by :meth:`HumanRelay.expire` or as the answer to an attendant who writes; it is the one message of this package
that is repeated after a doubt, because hearing twice who is next costs nothing and not hearing it costs the
conversation. After five minutes with none accepted, the contact goes back to the agent.

**Two clocks.** A contact in line for too long goes back to the agent; so does one whose conversation nobody
touched for a while, after the attendant was reminded once (:meth:`HumanRelay.expire`,
:meth:`HumanRelay.remind`).

**An ending has one edge.** A message is sent only while its conversation is open, and marking the activity
is the step that says so (:meth:`HandoffStore.touch`), just before the send. A sweep that found the
conversation silent ends it only if nobody wrote since (:meth:`HandoffStore.finish`, ``quiet_since``). And nobody
ends a conversation while its notice may be on its way (:meth:`HandoffStore.call`): the notice would be read after
the next conversation began, and the answer to the one contact would go to the other.

**What stays open.** Each of these is counted by ``tests/unit/relay_storm.py``, and none of them gives a text to
somebody it was not written for:

* a message ALREADY marked when the conversation ended, whose send was beginning or on its way, may arrive after
  the goodbye. It lasts one send, and it goes to the person it was written to. A contact who is with a person
  again within that send reads it, and the goodbye, in the new conversation: it takes a new handoff in less time
  than one message takes to arrive, and a turn of the agent in between normally takes longer;
* what a contact wrote in line and was not carried when the conversation ended is not sent after it. The contact
  heard the goodbye, and the lines are in :meth:`HandoffStore.messages`, for the host to give to the agent. The
  log says how many only when the notice had been accepted: ended before it, nobody read any of them;
* a message whose answer was lost is not sent again, and nobody knows whether it arrived;
* a process that dies takes with it what it had in hand: the lines it was carrying, which stay in the store, and
  a goodbye it had not said. The row is right, so the next message goes where it should.

**Nothing is said twice, and nothing that failed is said to have gone.** The announcement of an ending
belongs to whoever ended it (:meth:`HandoffStore.finish` answers ``True`` once), a reminder is marked before
it is sent, and every method answers what became of its messages
(:class:`~cogno_gateway.relay.delivery.DeliveryState`): the attendant is told "sent" only about a message the
channel accepted.

**Whose it is.** Every row belongs to a company, and every method of the store takes it. A handoff is the way
out of a CONTACT, so the role is required and a role nobody listed has no handoff (:class:`HandoffRoles`).
What is said is the host's (:class:`~cogno_gateway.relay.wording.Wording`). A log line has an outcome and
digests: never a name, an id or a word of the conversation.
"""

from __future__ import annotations

import logging
import math
import time
import unicodedata
from dataclasses import dataclass, field, replace
from typing import (Any, Awaitable, Callable, Mapping, Optional, Protocol, Sequence, runtime_checkable)
from uuid import uuid4

from cogno_gateway.failure import failure_status, without_text
from cogno_gateway.relay._log import Digest, closed_set, digest_of, word_in
from cogno_gateway.relay.delivery import DeliveryState, state_of, state_of_failure
from cogno_gateway.relay.wording import Wording

__all__ = [
    "ACTIVE",
    "AGENT_IN",
    "CLIENT_IN",
    "CLOSED_STATUSES",
    "EXPIRED",
    "EXPIRED_IDLE",
    "FINISHED",
    "FinishOutcome",
    "Handoff",
    "HandoffRoles",
    "HandoffStore",
    "HandoffTimes",
    "HumanRelay",
    "InMemoryHandoffStore",
    "OPEN_REFUSALS",
    "QUEUED",
    "RelayCommands",
    "RelayOptions",
    "RelayOutcome",
    "START_REFUSALS",
    "SYSTEM_REMINDER",
    "Sender",
    "StartOutcome",
    "SweepOutcome",
    "UNREACHABLE",
    "chosen_id",
    "contact_handle",
    "render_recent",
]

logger = logging.getLogger(__name__)

#: ``(recipient, text)``: the channel's send, given by the host. What it answers is read by
#: :func:`~cogno_gateway.relay.delivery.state_of`: a ``DeliveryState``, a ``SendOutcome``, a
#: ``SendResult``. One that answers nothing leaves every message in doubt.
#:
#: A sender that also has ``on_thread(recipient, text, session_id)`` is called by it for every text to the
#: CONTACT, with the ``session_id`` the conversation was opened with: it says which channel they wrote from, and
#: a contact whom no directory holds has nothing else that does. A text to the attendant, and one of a
#: conversation that was opened without a session, takes the plain call.
Sender = Callable[[str, str], Awaitable[Any]]

ACTIVE = "active"
QUEUED = "queued"
FINISHED = "finished"
EXPIRED = "expired"
EXPIRED_IDLE = "expired_idle"
#: Closed as soon as it was opened: the notice to the attendant certainly did not arrive.
UNREACHABLE = "unreachable"
CLOSED_STATUSES = frozenset({FINISHED, EXPIRED, EXPIRED_IDLE, UNREACHABLE})

#: The direction of a kept message. The reminder is a mark with no text.
CLIENT_IN = "client_in"
AGENT_IN = "agent_in"
SYSTEM_REMINDER = "system_reminder"
_DIRECTIONS = frozenset({CLIENT_IN, AGENT_IN, SYSTEM_REMINDER})


def _blank(value: Any) -> bool:
    return not isinstance(value, str) or not value.strip()


def _nobody(*ids: Any) -> bool:
    """Is one of these ids missing? One that is there is text: a number matches no row, and would read as somebody
    who is in no handoff."""
    if not all(i is None or isinstance(i, str) for i in ids):
        raise ValueError("an id is text")
    return any(_blank(i) for i in ids)


# ── what the host chose ──────────────────────────────────────────────────────────────────────────
def chosen_id(settings: Any, key: str) -> str:
    """The id a company picked under ``key`` of its settings (who receives its contacts, which room), or
    ``""``: no settings, no key, blank and only spaces all read as nobody. The one read, so the sentence
    that promises a person and the handoff that calls one cannot disagree about who is there."""
    if not isinstance(settings, Mapping):
        return ""
    return str(settings.get(key) or "").strip()


def contact_handle(contact_id: Any, email: Any, *, is_phone_channel: bool,
                   canonical: "Callable[[str], str]", max_digits: int = 15) -> str:
    """How a person of the team can reach a contact directly: ``+`` and the number when the channel's id is
    one, else the e-mail, else ``""``. An id that is no phone number (a hidden one, a username, a group's)
    is never shown as if it were.

    It is personal data: it goes in the message to the team, and nowhere else."""
    try:
        if is_phone_channel is True:
            number = str(canonical(str(contact_id or "")) or "")
            if number.isascii() and number.isdigit() and len(number) <= max_digits:
                return "+" + number
        return str(email or "").strip()
    except Exception:  # noqa: BLE001 — a handle is never worth failing a handoff over
        return ""


@dataclass(frozen=True)
class HandoffRoles:
    """Who may be handed to a person. A handoff is the way out of somebody outside the company; a member of
    the staff has nobody to be handed TO, and one opened for them puts a colleague in front of a
    conversation that asked for no one.

    ``contacts`` and ``staff`` are roles in upper case. A role in neither, a blank one and ``None`` are
    refused. ``unknown_is_contact=True`` reads them as a contact: nobody is then left without a way out by a
    missing field, and a role that was misspelled or made up opens a handoff."""

    contacts: "frozenset[str]"
    staff: "frozenset[str]"
    unknown_is_contact: bool = False
    token_prefix: str = "refused_role:"

    def __post_init__(self) -> None:
        if not self.contacts or self.contacts & self.staff:
            raise ValueError("a role is a contact's or the staff's, and there is at least one contact's")

    def name(self, role: "Optional[str]") -> str:
        """``role`` as the decision reads it: always a word of the two sets, or ``UNKNOWN``."""
        known = str(role or "").strip().upper()
        if known in self.contacts or known in self.staff:
            return known
        return min(self.contacts) if self.unknown_is_contact is True else "UNKNOWN"

    def may_hand_off(self, role: "Optional[str]") -> bool:
        """May somebody of this role be handed to a person?"""
        return self.name(role) in self.contacts

    def refusal_token(self, role: "Optional[str]") -> str:
        """The refusal, as a word of a closed set: it names the role the decision used, never the text that
        arrived."""
        return self.token_prefix + self.name(role)


@dataclass(frozen=True)
class HandoffTimes:
    """The two clocks a company may set, in minutes, and what they may be: the reminder from 0 (none) to
    ``reminder_max``, the end of a silent conversation from ``idle_min`` to ``idle_max``. There is no value
    that means "never"."""

    reminder_default: int
    reminder_max: int
    idle_default: int
    idle_min: int
    idle_max: int

    def __post_init__(self) -> None:
        values = (self.reminder_default, self.reminder_max, self.idle_default, self.idle_min, self.idle_max)
        if any(not isinstance(v, int) or isinstance(v, bool) for v in values) or not (
                0 <= self.reminder_default <= self.reminder_max
                and 0 < self.idle_min <= self.idle_default <= self.idle_max
                and self.reminder_default < self.idle_default):
            raise ValueError("the clocks of a handoff do not fit in one another")

    def read(self, reminder: Any, idle: Any) -> "tuple[int, int]":
        """``(reminder, idle)`` of one company, each brought into its range. What is missing or is no
        number, and a reminder that would come after the end, read as the defaults."""
        first = self._clamp(reminder, self.reminder_default, 0, self.reminder_max)
        last = self._clamp(idle, self.idle_default, self.idle_min, self.idle_max)
        if first and first >= last:
            return self.reminder_default, self.idle_default
        return first, last

    @staticmethod
    def _clamp(value: Any, default: int, low: int, high: int) -> int:
        if isinstance(value, bool):
            return default
        try:
            return max(low, min(int(value), high))
        except (TypeError, ValueError, OverflowError):
            return default


# ── what the attendant types ─────────────────────────────────────────────────────────────────────
def _plain_fold(text: Any) -> str:
    """``text`` with no accents and no case."""
    marks = unicodedata.normalize("NFKD", str(text or ""))
    return "".join(c for c in marks if not unicodedata.combining(c)).casefold()


@dataclass(frozen=True)
class RelayCommands:
    """The words an attendant ends and looks back with, in the languages the host's people speak.

    ``finish`` in the form ``fold`` gives (no accents, no capitals). The whole message has to BE one of them,
    with or without a slash and a full stop: a word inside a sentence is a sentence, and is relayed.
    ``history`` as they are typed, and only the first word counts, so a number may follow it.

    ``search_name(query, [(id, label), ...], said="")`` is the host's search by name; its answer is read by
    ``chosen`` and ``options``. When it finds one of the ending words in a single word that is none of them,
    that word is a slip: it is not relayed, because the contact would read it. ``None`` has no such search,
    so only an exact word is a command and any other is carried."""

    finish: "frozenset[str]" = frozenset({"finish", "end"})
    history: "frozenset[str]" = frozenset({"/history"})
    fold: Callable[[str], str] = _plain_fold
    search_name: "Optional[Callable[..., Any]]" = None
    history_default: int = 10
    history_max: int = 50
    history_reply_chars: int = 500

    #: No command is this long, so a longer word is a slip of none.
    _MAX_WORD = 32

    def __post_init__(self) -> None:
        numbers = (self.history_default, self.history_max, self.history_reply_chars)
        if any(not isinstance(n, int) or isinstance(n, bool) or n < 1 for n in numbers):
            raise ValueError("the history needs whole numbers above zero")
        if not self.finish or not all(w and w == w.strip() for w in self.finish | self.history):
            raise ValueError("an attendant needs a word to end with")

    def flat(self, text: Any) -> str:
        """``text`` folded and on one line: how two messages are compared."""
        return " ".join(self.fold(str(text or "")).split())

    def is_finish(self, text: Any) -> bool:
        """Is this message, the whole of it, the word that ends the conversation?"""
        core = self.flat(text).strip("/\\")
        while core and unicodedata.category(core[-1]).startswith("P"):
            core = core[:-1]
        return core in self.finish

    def is_history(self, text: Any) -> bool:
        """Does this message ask for the earlier conversation?"""
        words = str(text or "").strip().lower().split(maxsplit=1)
        return bool(words) and words[0] in self.history

    def is_mistyped(self, text: Any) -> bool:
        """Did the attendant try a command that is none? A message that starts with a slash, or ONE word
        that ``search_name`` finds among the words that end. Asked after the two above."""
        if str(text or "").strip()[:1] in ("/", "\\"):
            return True
        words = self.flat(text).strip("/\\").split()
        if self.search_name is None or len(words) != 1 or len(words[0]) > self._MAX_WORD:
            return False
        found = self.search_name(words[0], [(w, w) for w in sorted(self.finish)], said="")
        return getattr(found, "chosen", None) is not None or bool(getattr(found, "options", None))

    def history_limit(self, text: Any) -> int:
        """How many turns were asked for, from 1 to ``history_max``."""
        words = str(text or "").strip().split(maxsplit=2)
        if len(words) > 1:
            try:
                return max(1, min(int(words[1]), self.history_max))
            except ValueError:
                pass
        return min(self.history_default, self.history_max)


# ── what the attendant walks into ────────────────────────────────────────────────────────────────
def _one_line(text: Any, cap: int) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= cap else flat[:cap - 1].rstrip() + "…"


def render_recent(transcript: "Optional[Sequence[Any]]", *, limit: int, chars: int, current: str = "",
                  contact: str = "Contact", agent: str = "Agent") -> str:
    """The last messages before a person was called, one per line, for the attendant to read first.

    ``transcript`` is ``(contact, reply, …)`` rows, the oldest first; ``current`` the message being answered
    now, which no transcript has yet and which is often the one that explains the call. A row that is not a
    pair is skipped. Each message is put on ONE line and cut to ``chars``: with a line break of its own a
    contact could write a line that reads as the agent's.

    ``limit`` is a floor. When the cut falls between a question and its answer, the question comes along."""
    if any(not isinstance(n, int) or isinstance(n, bool) for n in (limit, chars)) or chars < 1:
        raise ValueError("a transcript is cut to whole numbers")
    who, bot = _one_line(contact, 120), _one_line(agent, 120)
    said: "list[tuple[bool, str]]" = []
    for row in transcript or []:
        if not isinstance(row, (list, tuple)):
            continue
        for of_agent, text in enumerate(row[:2]):
            line = _one_line(text, chars)
            if line:
                said.append((bool(of_agent), line))
    now = _one_line(current, chars)
    if now:
        said.append((False, now))
    if limit <= 0 or not said:
        return ""
    take = limit + 1 if len(said) > limit and said[-limit][0] else limit
    return "\n".join(f"{bot if of_agent else who}: {line}" for of_agent, line in said[-take:])


# ── the rows ─────────────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Handoff:
    """One conversation with a person, open or in line. The ids and the name of people are not in the
    ``repr``.

    ``called_at`` is when somebody last began to tell the attendant that it is their turn with this contact,
    ``None`` while it is in line. ``announced_at`` is when the channel ACCEPTED that notice, ``None`` until
    then: an active conversation without it carries nothing yet."""

    id: str
    tenant_id: str
    client_id: str = field(repr=False)
    agent_id: str = field(repr=False)
    session_id: str = field(default="", repr=False)
    client_label: str = field(default="", repr=False)
    trigger_reason: str = field(default="", repr=False)
    status: str = ACTIVE
    created_at: float = 0.0
    last_activity_at: float = 0.0
    called_at: Optional[float] = None
    announced_at: Optional[float] = None


#: Why :meth:`HandoffStore.open` wrote nothing. ``already_open``: the client has an open row. ``both_sides``:
#: the attendant is the client of an open row, or the client is the attendant of one.
OPEN_REFUSALS = frozenset({"already_open", "both_sides"})


@runtime_checkable
class HandoffStore(Protocol):
    """The handoffs of every company and the messages they carried. Every method that names a row names its
    company, and answers nothing about another's. Nothing here deletes: how long a closed row and the words in it
    are kept is for the host to say, and to do.

    **These are one step each**, and a database adapter has to make them so (a transaction that locks the
    attendant, a unique index), because two processes may ask at once:

    * :meth:`open` looks for an open row (active or in line) of the client, for one that has either of the
      two on the other side, looks whether the attendant is free, and writes;
    * :meth:`promote` and :meth:`finish` change a row only from the state it is expected in, and answer
      one caller;
    * :meth:`call` lets one caller at a time tell the attendant, or end the conversation before they were told,
      and :meth:`mark_announced` answers one of them and hands over, in that same step, what the contact wrote
      while they waited;
    * :meth:`touch` marks an activity only in a row that is active, and :meth:`finish` with ``quiet_since``
      ends one only if nobody did: whichever comes first, the other changes nothing;
    * :meth:`record_message` keeps a line for a contact who waits only while they do (``waiting``);
    * :meth:`mark_reminded` answers ``True`` once in the life of a row."""

    async def open(self, tenant_id: str, client_id: str, agent_id: str, *, client_label: str,
                   session_id: str = "", reason: str = "") -> "Handoff | str":
        """A new row: ``active`` when the attendant has no other active one, and called now
        (:attr:`Handoff.called_at`); else ``queued``. A word of :data:`OPEN_REFUSALS` when there is none."""
        ...

    async def active_by_client(self, tenant_id: str, client_id: str) -> "Optional[Handoff]": ...
    async def active_by_agent(self, tenant_id: str, agent_id: str) -> "Optional[Handoff]": ...
    async def active_by_id(self, tenant_id: str, handoff_id: str) -> "Optional[Handoff]": ...
    async def queued_by_client(self, tenant_id: str, client_id: str) -> "Optional[Handoff]": ...

    async def queued_for_agent(self, tenant_id: str, agent_id: str) -> "list[Handoff]":
        """The attendant's line, the oldest first."""
        ...

    async def open_for_tenant(self, tenant_id: str) -> "list[Handoff]":
        """The company's active and queued rows, the oldest first."""
        ...

    async def uncalled(self, *, called_before: float) -> "list[Handoff]":
        """Of EVERY company, the oldest first, whose turn it is while their attendant was not told: the first
        in line of each attendant who has no active conversation, and each active one that was not announced
        and that nobody called after ``called_before``."""
        ...

    async def promote(self, tenant_id: str, handoff_id: str) -> bool:
        """``queued`` → ``active``, and called now, only while neither the client nor the attendant has an
        active one. ``False`` when nothing changed."""
        ...

    async def call(self, tenant_id: str, handoff_id: str, *, at: float, called_before: float) -> bool:
        """The caller is about to tell the attendant again, or to end a conversation they were not told of:
        :attr:`Handoff.called_at` becomes ``at``, only in an active row that was not announced and that nobody
        called after ``called_before``. ``False`` when nothing changed, and then the caller does neither."""
        ...

    async def mark_announced(self, tenant_id: str, handoff_id: str, *, at: float) -> "Optional[list[str]]":
        """The channel accepted the notice of this active conversation: :attr:`Handoff.announced_at`, and its
        silent clock starts there. Answers the messages kept for the contact until this step, the oldest
        first, for the caller to carry: a later one is carried by whoever relays it. ``None``, and never an
        empty list, when it is not active or was announced already."""
        ...

    async def touch(self, tenant_id: str, handoff_id: str, *, at: float,
                    was: "Optional[float]" = None) -> "Optional[float]":
        """Somebody wrote ``at`` that moment: the silent clock of an ACTIVE row starts again, and never goes
        back. Answers the activity before this one, or ``None`` when the row is not active and nothing
        changed. With ``was`` it takes a touch back: only while the last activity is exactly ``was``, it
        becomes ``at``."""
        ...

    async def finish(self, tenant_id: str, handoff_id: str, *, status: str = FINISHED,
                     was: "Optional[str]" = None, quiet_since: "Optional[float]" = None) -> bool:
        """An open row → one of :data:`CLOSED_STATUSES`. ``False`` when it was no longer open, no longer in
        the state ``was`` names, or somebody wrote after ``quiet_since``."""
        ...

    async def stale(self, *, now: float, queue_ttl_s: "Optional[float]",
                    idle_ttl_s: "Optional[float]") -> "list[Handoff]":
        """The rows of EVERY company in line for more than ``queue_ttl_s``, or silent for more than
        ``idle_ttl_s``, the oldest first. ``None`` leaves that clock out."""
        ...

    async def record_message(self, tenant_id: str, handoff_id: str, direction: str, message: str, *,
                             waiting: bool = False) -> bool:
        """Keep one message. With ``waiting``, only while the contact waits (in line, or active and not
        announced): ``False``, and nothing is kept, when they do not. ``LookupError`` when the company has no
        such row."""
        ...

    async def messages(self, tenant_id: str, handoff_id: str) -> "list[tuple[str, str]]":
        """``(direction, message)``, the oldest first."""
        ...

    async def mark_reminded(self, tenant_id: str, handoff_id: str) -> bool:
        """Leave the mark :data:`SYSTEM_REMINDER` among the messages. ``False`` when it is there."""
        ...

    async def unmark_reminded(self, tenant_id: str, handoff_id: str) -> None:
        """Take the mark back: the reminder certainly did not arrive."""
        ...


class InMemoryHandoffStore:
    """The handoffs of one process, for development and tests. No method awaits anything between reading and
    writing, which is what makes each of them one step here."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._by_id: "dict[str, Handoff]" = {}
        self._messages: "dict[str, list[tuple[str, str]]]" = {}

    def _where(self, tenant_id: str, status: str, *, client_id: "Optional[str]" = None,
               agent_id: "Optional[str]" = None) -> "list[Handoff]":
        found = [h for h in self._by_id.values()
                 if h.tenant_id == tenant_id and h.status == status
                 and (client_id is None or h.client_id == client_id)
                 and (agent_id is None or h.agent_id == agent_id)]
        return sorted(found, key=lambda h: h.created_at)

    def _open(self, tenant_id: str, **who: str) -> "list[Handoff]":
        return self._where(tenant_id, ACTIVE, **who) + self._where(tenant_id, QUEUED, **who)

    def _own(self, tenant_id: str, handoff_id: str) -> "Optional[Handoff]":
        row = self._by_id.get(handoff_id)
        return row if row is not None and row.tenant_id == tenant_id else None

    async def open(self, tenant_id: str, client_id: str, agent_id: str, *, client_label: str,
                   session_id: str = "", reason: str = "") -> "Handoff | str":
        if _blank(tenant_id) or _blank(client_id) or _blank(agent_id) or client_id == agent_id:
            raise ValueError("a handoff needs a company, a client and somebody else to attend them")
        if self._open(tenant_id, client_id=client_id):
            return "already_open"
        if self._open(tenant_id, client_id=agent_id) or self._open(tenant_id, agent_id=client_id):
            return "both_sides"
        busy = bool(self._where(tenant_id, ACTIVE, agent_id=agent_id))
        now = self._clock()
        row = Handoff(id=uuid4().hex, tenant_id=tenant_id, client_id=client_id, agent_id=agent_id,
                      session_id=session_id, client_label=client_label, trigger_reason=reason,
                      status=QUEUED if busy else ACTIVE, created_at=now, last_activity_at=now,
                      called_at=None if busy else now)
        self._by_id[row.id] = row
        return row

    async def active_by_client(self, tenant_id: str, client_id: str) -> "Optional[Handoff]":
        return next(iter(self._where(tenant_id, ACTIVE, client_id=client_id)), None)

    async def active_by_agent(self, tenant_id: str, agent_id: str) -> "Optional[Handoff]":
        return next(iter(self._where(tenant_id, ACTIVE, agent_id=agent_id)), None)

    async def active_by_id(self, tenant_id: str, handoff_id: str) -> "Optional[Handoff]":
        row = self._own(tenant_id, handoff_id)
        return row if row is not None and row.status == ACTIVE else None

    async def queued_by_client(self, tenant_id: str, client_id: str) -> "Optional[Handoff]":
        return next(iter(self._where(tenant_id, QUEUED, client_id=client_id)), None)

    async def queued_for_agent(self, tenant_id: str, agent_id: str) -> "list[Handoff]":
        return self._where(tenant_id, QUEUED, agent_id=agent_id)

    async def open_for_tenant(self, tenant_id: str) -> "list[Handoff]":
        return sorted(self._open(tenant_id), key=lambda h: h.created_at)

    @staticmethod
    def _unanswered(row: Handoff, called_before: float) -> bool:
        return row.status == ACTIVE and row.announced_at is None and (
            row.called_at is None or row.called_at <= called_before)

    async def uncalled(self, *, called_before: float) -> "list[Handoff]":
        turn: "dict[tuple[str, str], Handoff]" = {}          # an attendant has one active row, or a line
        for h in sorted(self._by_id.values(), key=lambda h: h.created_at):
            if self._unanswered(h, called_before) or (
                    h.status == QUEUED and not self._where(h.tenant_id, ACTIVE, agent_id=h.agent_id)):
                turn.setdefault((h.tenant_id, h.agent_id), h)
        return list(turn.values())

    async def promote(self, tenant_id: str, handoff_id: str) -> bool:
        row = self._own(tenant_id, handoff_id)
        if (row is None or row.status != QUEUED
                or self._where(tenant_id, ACTIVE, client_id=row.client_id)
                or self._where(tenant_id, ACTIVE, agent_id=row.agent_id)):
            return False
        now = self._clock()
        self._by_id[handoff_id] = replace(row, status=ACTIVE, last_activity_at=now, called_at=now)
        return True

    async def call(self, tenant_id: str, handoff_id: str, *, at: float, called_before: float) -> bool:
        row = self._own(tenant_id, handoff_id)
        if row is None or not self._unanswered(row, called_before):
            return False
        self._by_id[handoff_id] = replace(row, called_at=at)
        return True

    async def mark_announced(self, tenant_id: str, handoff_id: str, *, at: float) -> "Optional[list[str]]":
        row = self._own(tenant_id, handoff_id)
        if row is None or row.status != ACTIVE or row.announced_at is not None:
            return None
        self._by_id[handoff_id] = replace(row, announced_at=at,
                                          last_activity_at=max(at, row.last_activity_at))
        return [m for d, m in self._messages.get(handoff_id, []) if d == CLIENT_IN]

    async def touch(self, tenant_id: str, handoff_id: str, *, at: float,
                    was: "Optional[float]" = None) -> "Optional[float]":
        row = self._own(tenant_id, handoff_id)
        if row is None or row.status != ACTIVE or was not in (None, row.last_activity_at):
            return None
        self._by_id[handoff_id] = replace(
            row, last_activity_at=max(at, row.last_activity_at) if was is None else at)
        return row.last_activity_at

    async def finish(self, tenant_id: str, handoff_id: str, *, status: str = FINISHED,
                     was: "Optional[str]" = None, quiet_since: "Optional[float]" = None) -> bool:
        if status not in CLOSED_STATUSES:
            raise ValueError("a handoff is closed into a closed status")
        row = self._own(tenant_id, handoff_id)
        if row is None or row.status not in ((ACTIVE, QUEUED) if was is None else (was,)) or (
                quiet_since is not None and row.last_activity_at > quiet_since):
            return False
        self._by_id[handoff_id] = replace(row, status=status)
        return True

    async def stale(self, *, now: float, queue_ttl_s: "Optional[float]",
                    idle_ttl_s: "Optional[float]") -> "list[Handoff]":
        found = []
        for h in self._by_id.values():
            if h.status == QUEUED and queue_ttl_s is not None and now - h.created_at > queue_ttl_s:
                found.append(h)
            elif h.status == ACTIVE and idle_ttl_s is not None and (
                    now - max(h.last_activity_at, h.created_at) > idle_ttl_s):
                found.append(h)
        return sorted(found, key=lambda h: h.created_at)

    async def record_message(self, tenant_id: str, handoff_id: str, direction: str, message: str, *,
                             waiting: bool = False) -> bool:
        if direction not in _DIRECTIONS:
            raise ValueError("a message of a handoff has a direction")
        row = self._own(tenant_id, handoff_id)
        if row is None:
            raise LookupError("this company has no such handoff")
        if waiting is True and row.status != QUEUED and (row.status != ACTIVE or row.announced_at is not None):
            return False
        self._messages.setdefault(handoff_id, []).append((direction, message))
        return True

    async def messages(self, tenant_id: str, handoff_id: str) -> "list[tuple[str, str]]":
        if self._own(tenant_id, handoff_id) is None:
            return []
        return list(self._messages.get(handoff_id, []))

    async def mark_reminded(self, tenant_id: str, handoff_id: str) -> bool:
        if self._own(tenant_id, handoff_id) is None or any(
                d == SYSTEM_REMINDER for d, _ in self._messages.get(handoff_id, [])):
            return False
        self._messages.setdefault(handoff_id, []).append((SYSTEM_REMINDER, ""))
        return True

    async def unmark_reminded(self, tenant_id: str, handoff_id: str) -> None:
        if self._own(tenant_id, handoff_id) is not None:
            self._messages[handoff_id] = [m for m in self._messages.get(handoff_id, [])
                                          if m[0] != SYSTEM_REMINDER]


# ── the relay ────────────────────────────────────────────────────────────────────────────────────
#: Why :meth:`HumanRelay.start` opened nothing. Closed set.
START_REFUSALS = OPEN_REFUSALS | {"role", "disabled", "nobody_to_attend", "agent_unreachable"}


@dataclass(frozen=True)
class StartOutcome:
    """``handoff`` is the row that was opened, or ``None`` and ``refused`` says why
    (:data:`START_REFUSALS`). ``agent`` and ``client`` are what became of the notice to each; the client's is
    ``UNKNOWN`` when they were called out of the line, or the conversation ended, before it was sent: they heard
    that instead. An active
    row whose ``announced_at`` is ``None`` carries nothing yet: the notice to the attendant ended in doubt."""

    handoff: Optional[Handoff] = None
    refused: str = ""
    agent: DeliveryState = DeliveryState.NOT_SENT
    client: DeliveryState = DeliveryState.NOT_SENT

    def __bool__(self) -> bool:
        return self.handoff is not None


@dataclass(frozen=True)
class RelayOutcome:
    """``handled``: the message belonged to a handoff, so the host runs no turn. It is what ``bool()``
    reads. ``kind`` is ``none``, ``client``, ``agent``, ``queued``, ``finished``, ``history``, ``mistyped``,
    ``repeat``, ``already_closed`` or ``late``: the attendant wrote it before the conversation that is open
    now, or the one they wrote it in ended first, so it was carried nowhere.

    ``queued``: it is kept, and carried when the attendant was told whom they are with.

    ``delivery`` is what became of the message it was carried in, ``None`` when there was none to carry: a
    host that reads ``NOT_SENT`` there, as every ``late`` one says, tells whoever wrote it."""

    handled: bool
    kind: str = "none"
    delivery: "Optional[DeliveryState]" = None

    def __bool__(self) -> bool:
        return self.handled


@dataclass(frozen=True)
class FinishOutcome:
    """``closed`` is false when nothing was ended, and then nothing was said: somebody else had already ended it,
    or the attendant is being told whom they are with at this moment, and it is still open
    (:meth:`HumanRelay.finish`). ``promoted`` is the conversation the attendant got next."""

    closed: bool
    agent: DeliveryState = DeliveryState.NOT_SENT
    client: DeliveryState = DeliveryState.NOT_SENT
    promoted: Optional[Handoff] = None

    def __bool__(self) -> bool:
        return self.closed


@dataclass(frozen=True)
class SweepOutcome:
    """How many rows a pass ended or reminded, how many of the messages it had to send certainly did not go,
    and how many contacts it called because it was their turn and their attendant had not been told."""

    changed: int = 0
    not_sent: int = 0
    called: int = 0


@dataclass(frozen=True)
class RelayOptions:
    """What a host may loosen, each by the literal ``True`` and each with what it costs.

    ``raise_errors``: an exception of the sender, of the history or of ``on_finish`` leaves the method, by its
    class, its answer and its status (:func:`cogno_gateway.failure.without_text`). What was left to do is not
    done: a client not told that the conversation ended, a contact in line not called.
    ``mark_reminder_after_sending``: the reminder is marked when it went out. Two passes at once send two,
    and one whose answer was lost is sent again.
    ``confirm_in_doubt``: what may not have arrived, and a rehearsal, are read as accepted. The attendant is
    told "sent" about a first message that may not be there, and a conversation begins with a notice nobody
    may have read, so what they write to the last contact can reach the next one. For a sender that answers
    nothing, with which no conversation ever begins otherwise."""

    raise_errors: bool = False
    mark_reminder_after_sending: bool = False
    confirm_in_doubt: bool = False


#: How far ahead of this clock an arrival may be. Further than that it is not a moment in seconds, or not
#: of this clock, and comparing it would let everything through.
_AHEAD_S = 300.0
#: How many times a contact who keeps changing places is looked for. A row changes place twice in its life.
_LOOKS = 4
#: No notice takes longer than this to be taken by the channel or to fail. After it, whoever was telling the
#: attendant is not any more: the answer was a doubt, or the process died. It may be told again.
_CALL_S = 60.0
#: How long the attendant is called with no notice accepted. Then the contact goes back to the agent.
_CALLED_FOR_S = 300.0


class HumanRelay:
    """The relay of one deployment, over one :class:`HandoffStore`.

    Every method takes the ``send`` of the company it is about: the host routes each recipient to the channel
    THEY live on, which may not be the other one's.

    ``reasons`` is the closed set of the reasons this host opens a handoff for, as words of its code. The
    ``reason`` of :meth:`start` is written in a log line only when it is one of them, and as ``other``
    otherwise: without the set, always."""

    def __init__(self, store: HandoffStore, *, wording: Wording, roles: HandoffRoles, times: HandoffTimes,
                 commands: RelayCommands = RelayCommands(), options: RelayOptions = RelayOptions(),
                 reasons: "frozenset[str]" = frozenset(),
                 digest: Optional[Digest] = None, clock: Callable[[], float] = time.time) -> None:
        self.store = store
        self.wording = wording
        self.roles = roles
        self.times = times
        self.commands = commands
        self.options = options
        self._reasons = closed_set(reasons)
        self._digest = digest
        self._clock = clock

    # ── to begin ─────────────────────────────────────────────────────────────────────────────────
    async def start(self, *, tenant_id: str, client_id: str, agent_id: str, client_label: str,
                    client_role: "Optional[str]", enabled: bool, reason: str, send: Sender, lang: str = "",
                    session_id: str = "", recent: str = "") -> StartOutcome:
        """Open a handoff, or put it in line, when the agent asked for one and the company's plan has it
        (``enabled``, the literal ``True``).

        ``client_role`` has to be said. ``recent`` (:func:`render_recent`) goes to the attendant as its own
        message, and is a courtesy: that it did not go changes nothing.

        The contact is told that a person was let know only when the notice to that person MAY have arrived,
        and that what they write goes there only when it was accepted: until then it is kept, and that is what
        they hear. If it certainly did not arrive, the row is closed at once, the contact is told nothing and
        the refusal is ``agent_unreachable``: the agent goes on, and the host chooses the words."""
        if not self.roles.may_hand_off(client_role):
            logger.info("event=relay_role_refused token=%s reason=%s tenant_sha=%s",
                        self.roles.refusal_token(client_role), word_in(reason, self._reasons),
                        self._sha(tenant_id))
            return StartOutcome(refused="role")
        if enabled is not True:
            return StartOutcome(refused="disabled")
        if _blank(tenant_id) or _blank(agent_id) or _blank(client_id) or client_id == agent_id:
            return StartOutcome(refused="nobody_to_attend")
        row = await self.store.open(tenant_id, client_id, agent_id, client_label=client_label,
                                    session_id=session_id, reason=reason)
        if not isinstance(row, Handoff):
            return StartOutcome(refused=row)
        if row.status == QUEUED:
            waiting = len(await self.store.queued_for_agent(tenant_id, agent_id))
            told = await self._say(send, agent_id, "queued_agent", lang, client=client_label, n=waiting)
        else:
            told = await self._say(send, agent_id, "opening", lang, client=client_label)
        # From the state it was opened in: the attendant may have been told of a contact in line by the
        # notice that calls them, while this one was failing.
        if told is DeliveryState.NOT_SENT and (
                await self.store.finish(tenant_id, row.id, status=UNREACHABLE, was=row.status)
                or row.status == ACTIVE):
            return StartOutcome(refused="agent_unreachable")
        lines: "Optional[list[str]]" = None
        if row.status == ACTIVE and self._took(told):
            row, lines = await self._announced(row)
        if recent:
            await self._say(send, agent_id, "recent_header", lang, courtesy=True, recent=recent)
        await self._carry(row, lines or [], send, lang)      # written while the attendant was being told
        key = "queued_client" if row.status == QUEUED or row.announced_at is None else "opening_client"
        return StartOutcome(row, agent=told, client=await self._tell_contact(row, send, key, lang))

    # ── while it lasts ───────────────────────────────────────────────────────────────────────────
    async def in_handoff(self, tenant_id: str, sender_id: str) -> bool:
        """Is this person in a handoff now, attending, attended or in line? Only reads, and raises what the
        store raises, and ``ValueError`` for an id that is no text."""
        if _nobody(tenant_id, sender_id):
            return False
        # The line first: a row leaves it for a conversation, never the other way, so a contact who is
        # called between two of these readings is seen by the second.
        return (await self.store.queued_by_client(tenant_id, sender_id) is not None
                or await self.store.active_by_client(tenant_id, sender_id) is not None
                or await self.store.active_by_agent(tenant_id, sender_id) is not None)

    async def relay(self, *, tenant_id: str, sender_id: str, text: str, received_at: float, send: Sender,
                    on_finish: "Optional[Callable[[Handoff], Awaitable[Any]]]" = None,
                    assistant_name: "Optional[Callable[[], Awaitable[str]]]" = None,
                    language: "Optional[Callable[[], Awaitable[str]]]" = None,
                    history: "Optional[Callable[[str, str, int], Awaitable[list[tuple[str, str]]]]]" = None,
                    paused: "Optional[Callable[[], Awaitable[bool]]]" = None) -> RelayOutcome:
        """Carry one message, when ``sender_id`` is in a handoff. A false outcome says they are not, and the
        host runs its turn. Ids are text: any other type is a ``ValueError``, and not an outcome.

        ``received_at`` is when the message ARRIVED, in seconds of this relay's clock: the host stamps it
        when the channel hands the message over, before anything is made of it (a recording to a text, a
        wait for a lock). What the attendant wrote before :attr:`Handoff.announced_at`, a command included,
        is carried nowhere, and the outcome is ``late``.

        ``assistant_name``, ``language`` and ``paused`` are asked only when something has to be said.
        ``history(tenant_id, client_id, turns)`` reads the conversation before the handoff.

        An attendant's words that END the conversation or ask for its history come first. A slip of a command
        is not carried: the attendant is told so. A message equal to the attendant's last one is dropped, and
        does not count as activity: it is how an automatic reply of their phone looks, and it would keep a
        dead conversation open. A message the channel certainly did not take is kept out of that comparison,
        so writing it again sends it."""
        if _nobody(tenant_id, sender_id):
            return RelayOutcome(False)
        text = text or ""
        arrived = _moment(received_at)
        if arrived > self._now(None) + _AHEAD_S:
            raise ValueError("a message arrives before it is relayed: received_at is in seconds of this clock")
        attending = await self.store.active_by_agent(tenant_id, sender_id)
        if attending is not None and attending.client_id != attending.agent_id and (
                attending.announced_at is None or arrived <= attending.announced_at):
            return await self._late(attending, send, language)
        if attending is not None and self.commands.is_finish(text):
            closed = await self.finish(attending, send=send, on_finish=on_finish,
                                       assistant_name=assistant_name, paused=paused,
                                       lang=await self.wording.language(language))
            return RelayOutcome(True, "finished" if closed else "already_closed")
        if attending is not None and self.commands.is_history(text):
            lang = await self.wording.language(language)
            said = await self._history_text(attending, text, lang, history)
            state = await self._while_open(attending, lambda: self._deliver(send, sender_id, said, "agent"))
            return self._too_late(attending) if state is None else RelayOutcome(True, "history", state)

        carried = await self._from_contact(tenant_id, sender_id, text, send, language)
        if carried is not None:
            return carried
        if attending is None:
            return RelayOutcome(False)
        return await self._from_attendant(attending, text, send, language)

    async def _from_contact(self, tenant_id: str, sender_id: str, text: str, send: Sender,
                            language: "Optional[Callable[[], Awaitable[str]]]") -> "Optional[RelayOutcome]":
        """What a contact wrote, or ``None`` when they are in no handoff. The line is read first, and the
        message is kept there only while they are in it: called meanwhile, they are looked for again."""
        for _ in range(_LOOKS):
            waiting = await self.store.queued_by_client(tenant_id, sender_id)
            if waiting is not None:
                if waiting.client_id == waiting.agent_id:    # a row that bridges somebody to themselves
                    await self.store.finish(tenant_id, waiting.id)
                    return RelayOutcome(False)
                if await self.store.record_message(tenant_id, waiting.id, CLIENT_IN, text, waiting=True):
                    return RelayOutcome(True, "queued")
                continue
            attended = await self.store.active_by_client(tenant_id, sender_id)
            if attended is None:
                return None
            if attended.client_id == attended.agent_id:
                await self.store.finish(tenant_id, attended.id)
                return RelayOutcome(False)
            if attended.announced_at is None:                # their attendant may not know that it is their turn
                if await self.store.record_message(tenant_id, attended.id, CLIENT_IN, text, waiting=True):
                    return RelayOutcome(True, "queued")
                continue
            state = await self._to_attendant(attended, text, send, await self.wording.language(language))
            if state is None:                                # it ended: whoever wrote is looked for again
                continue
            await self.store.record_message(tenant_id, attended.id, CLIENT_IN, text)
            return RelayOutcome(True, "client", state)
        return RelayOutcome(True, "client", DeliveryState.NOT_SENT)      # it never stood still: say so

    async def _to_attendant(self, row: Handoff, text: str, send: Sender, lang: str,
                            **how: Any) -> "Optional[DeliveryState]":
        return await self._while_open(row, lambda: self._say(
            send, row.agent_id, "client_line", lang, client=row.client_label, text=text, **how))

    async def _carry(self, row: Handoff, lines: "list[str]", send: Sender, lang: str) -> None:
        """What was kept for the attendant, the oldest first, while the conversation is open. Nobody who
        wrote one is there to be told that it did not go, so a line the channel certainly refused is tried
        once more. What still did not go stays among the messages of the store, and a line of the log says
        how many."""
        done, errors = 0, ["none"]
        try:
            for message in lines:
                state = await self._to_attendant(row, message, send, lang, again=True)
                if state is DeliveryState.NOT_SENT:
                    state = await self._to_attendant(row, message, send, lang, errors=errors)
                if state is None:                            # it ended, and nobody reads the others
                    break
                done += state is not DeliveryState.NOT_SENT
        finally:
            if done < len(lines):
                error = errors[-1]
                logger.warning("event=relay_lines_not_carried tenant_sha=%s kept=%d of=%d error=%s",
                               self._sha(row.tenant_id), len(lines) - done, len(lines), error)

    async def _while_open(self, row: Handoff,
                          deliver: "Callable[[], Awaitable[DeliveryState]]") -> "Optional[DeliveryState]":
        """Send one message of an open conversation, or ``None`` when it ended first and nothing was sent.
        The activity is marked BEFORE the send, so no sweep ends a conversation somebody is writing in, and
        taken back when the message certainly did not go: it would keep a dead conversation open."""
        at = self._now(None)
        before = await self.store.touch(row.tenant_id, row.id, at=at)
        if before is None:
            return None
        state = DeliveryState.NOT_SENT
        try:
            state = await deliver()
        finally:
            if state is DeliveryState.NOT_SENT:
                await self.store.touch(row.tenant_id, row.id, at=before, was=at)
        return state

    def _too_late(self, row: Handoff) -> RelayOutcome:
        logger.info("event=relay_late_refused tenant_sha=%s", self._sha(row.tenant_id))
        return RelayOutcome(True, "late", DeliveryState.NOT_SENT)

    async def _late(self, row: Handoff, send: Sender,
                    language: "Optional[Callable[[], Awaitable[str]]]") -> RelayOutcome:
        """What the attendant wrote before they were told whom they are with now. It says so to the host, and
        to nobody else.

        When nobody is telling them any more they are told now, so that what they write next is carried."""
        if row.announced_at is None and (row.called_at is None
                                         or row.called_at <= self._now(None) - _CALL_S):
            await self._call_again(row, send, await self.wording.language(language))
        return self._too_late(row)

    def _took(self, told: DeliveryState) -> bool:
        """Was this message accepted? The one reading of it, for a notice and for a first message."""
        return told is DeliveryState.SENT or (
            told is not DeliveryState.NOT_SENT and self.options.confirm_in_doubt is True)

    async def _announced(self, row: Handoff) -> "tuple[Handoff, Optional[list[str]]]":
        """The attendant knows whom they are with. The row as it is now, and what was kept for them; ``None``
        when it ended first, or somebody else had told them."""
        at = self._now(None)
        lines = await self.store.mark_announced(row.tenant_id, row.id, at=at)
        return (row if lines is None else replace(row, announced_at=at)), lines

    async def _call_again(self, row: Handoff, send: Sender, lang: str) -> bool:
        """Tell the attendant again whom they are with, unless somebody is telling them. Did they hear it?"""
        at = self._now(None)
        if not await self.store.call(row.tenant_id, row.id, at=at, called_before=at - _CALL_S):
            return False
        told = await self._say(send, row.agent_id, "promoted", lang, client=row.client_label)
        return (await self._begun(row, told, send, lang)).announced_at is not None

    async def _begun(self, row: Handoff, told: DeliveryState, send: Sender, lang: str) -> Handoff:
        """What follows a notice: with one that was accepted, the attendant gets what the contact wrote while
        waiting and the contact is told it is their turn. With a doubt nothing follows yet."""
        if not self._took(told):
            return row
        row, lines = await self._announced(row)
        if lines is not None:
            await self._carry(row, lines, send, lang)
            await self._tell_contact(row, send, "promoted_client", lang)
        elif await self.store.active_by_id(row.tenant_id, row.id) is None:
            # It ended while the notice was on its way, and the goodbye may have been read before it.
            await self._say(send, row.agent_id, "finished_agent", lang, client=row.client_label)
        return row

    async def _tell_contact(self, row: Handoff, send: Sender, key: str, lang: str) -> DeliveryState:
        """Tell the contact where they are, only while they are there: whoever moved them told them so, and
        ``UNKNOWN`` says that it was somebody else."""
        now = await (self.store.queued_by_client(row.tenant_id, row.client_id) if row.status == QUEUED
                     else self.store.active_by_id(row.tenant_id, row.id))
        if now is None or now.id != row.id or (now.announced_at is None) is not (row.announced_at is None):
            return DeliveryState.UNKNOWN
        return await self._say(send, row.client_id, key, lang, thread=row.session_id)

    async def _from_attendant(self, row: Handoff, text: str, send: Sender,
                              language: "Optional[Callable[[], Awaitable[str]]]") -> RelayOutcome:
        if await self._is_mistyped(row.tenant_id, text):
            await self._say(send, row.agent_id, "bad_command", await self.wording.language(language))
            logger.info("event=relay_command_not_carried tenant_sha=%s", self._sha(row.tenant_id))
            return RelayOutcome(True, "mistyped")
        before = await self._said_by_attendant(row)
        if before and self.commands.flat(before[-1]) == self.commands.flat(text):
            logger.info("event=relay_repeat_dropped tenant_sha=%s", self._sha(row.tenant_id))
            return RelayOutcome(True, "repeat")
        state = await self._while_open(row, lambda: self._deliver(send, row.client_id, text, "client",
                                                                  thread=row.session_id))
        if state is None:
            return self._too_late(row)
        if state is DeliveryState.NOT_SENT:
            return RelayOutcome(True, "agent", state)
        await self.store.record_message(row.tenant_id, row.id, AGENT_IN, text)
        if (not before and self._took(state)
                and (await self._said_by_attendant(row))[:1] == [text]):     # of two at once, one is the first
            await self._say(send, row.agent_id, "first_relayed", await self.wording.language(language),
                            client=row.client_label)
        return RelayOutcome(True, "agent", state)

    async def _said_by_attendant(self, row: Handoff) -> "list[str]":
        return [m for d, m in await self.store.messages(row.tenant_id, row.id) if d == AGENT_IN]

    async def _is_mistyped(self, tenant_id: str, text: str) -> bool:
        """A search that fails cannot say the word is no slip, so it is not carried, and the attendant is
        told so."""
        async def _search() -> bool:
            return self.commands.is_mistyped(text)
        known, slip = await self._ask("search_name", tenant_id, _search)
        return slip if known else True

    async def _history_text(self, row: Handoff, asked: str, lang: str, history: Any) -> str:
        if history is None:
            return self.wording.say("history_unavailable", lang)
        known, turns = await self._ask("history", row.tenant_id, lambda: history(
            row.tenant_id, row.client_id, self.commands.history_limit(asked)))
        return (self.history_text(row.client_label, turns, lang) if known      # the conversation goes on
                else self.wording.say("history_unavailable", lang))

    def history_text(self, client_label: str, turns: "Sequence[tuple[str, str]]", lang: str = "") -> str:
        """The earlier conversation as the attendant reads it: ``(what the contact wrote, the reply)``, each
        reply cut to ``history_reply_chars``."""
        say, cap = self.wording.say, self.commands.history_reply_chars
        if not turns:
            return say("history_empty", lang, client=client_label)
        lines = []
        for i, (asked, answered) in enumerate(turns, 1):
            lines.append(say("history_turn_user", lang, i=i, client=client_label, text=asked))
            if answered:
                reply = answered.strip()
                if len(reply) > cap:
                    reply = reply[:cap].rstrip() + "..."
                lines.append(say("history_turn_ai", lang, text=reply))
        return say("history_header", lang, client=client_label, n=len(turns)) + "\n".join(lines)

    # ── to end ───────────────────────────────────────────────────────────────────────────────────
    async def finish(self, row: Handoff, *, send: Sender, lang: str = "",
                     on_finish: "Optional[Callable[[Handoff], Awaitable[Any]]]" = None,
                     assistant_name: "Optional[Callable[[], Awaitable[str]]]" = None,
                     paused: "Optional[Callable[[], Awaitable[bool]]]" = None,
                     promote: bool = True) -> FinishOutcome:
        """End an active handoff: the attendant's word and a button of a panel both come here.

        One that was not announced yet is not ended while its notice may be on its way: that notice would be read
        after the next conversation began, and the attendant would answer this contact in that one. Ask again when
        the row has an ``announced_at``, or a minute after the last notice (``called_at``).

        Whoever ends it announces it, once: ``on_finish`` (the host keeps what was said; the endings of
        :meth:`expire` have no such call), the attendant, the contact, and then the next in line is called, unless
        ``promote=False``, which leaves them to the next pass of :meth:`expire`. ``paused`` says that nobody
        answers after the attendant, and the contact is then promised nothing; that it could not be asked reads
        the same."""
        if not await self._ends(row):
            return FinishOutcome(False)
        if on_finish is not None:
            keep = on_finish
            await self._ask("on_finish", row.tenant_id, lambda: keep(row))   # they are still told
        name = await self.wording.assistant(assistant_name, lang or self.wording.fallback_lang)
        agent = await self._say(send, row.agent_id, "finished_agent", lang, client=row.client_label)
        client = await self._goodbye(send, row, "finished_client", "finished_client_paused", lang, name,
                                     await self._is_paused(paused, row.tenant_id))
        following = (await self.promote_next(tenant_id=row.tenant_id, agent_id=row.agent_id, send=send,
                                             lang=lang, assistant_name=assistant_name, paused=paused)
                     if promote else None)
        return FinishOutcome(True, agent, client, following)

    async def _ends(self, row: Handoff) -> bool:
        """End it in the store, once, unless somebody may be telling the attendant whom they are with."""
        if row.announced_at is None:
            if row.status == QUEUED and await self.store.finish(row.tenant_id, row.id, was=QUEUED):
                return True                                  # in line: no notice of it is on its way
            at = self._now(None)
            if not await self.store.call(row.tenant_id, row.id, at=at, called_before=at - _CALL_S):
                still = await self.store.active_by_id(row.tenant_id, row.id)      # announced since it was read?
                if still is None or still.announced_at is None:
                    return False
        return await self.store.finish(row.tenant_id, row.id)

    async def promote_next(self, *, tenant_id: str, agent_id: str, send: Sender, lang: str = "",
                           assistant_name: "Optional[Callable[[], Awaitable[str]]]" = None,
                           paused: "Optional[Callable[[], Awaitable[bool]]]" = None) -> Optional[Handoff]:
        """Open the oldest conversation in the attendant's line, if there is one: they get the notice and
        what the contact wrote while waiting, and the contact is told it is their turn. What the contact
        writes from the moment the notice was accepted is carried on its own, and may be read before those
        lines. After a doubt the row comes back with no ``announced_at``: nothing was carried, the contact was
        told nothing, and the notice is said again. A contact whose conversation ended meanwhile is not told
        that it is their turn.

        When the notice certainly did not reach the attendant, the conversation is closed and the contact is
        told that nobody could attend them: an attendant who does not know it is open would write to the
        contact without meaning to. The rest of the line keeps its place, and the next pass of
        :meth:`expire` calls the one who is first in it now."""
        for row in await self.store.queued_for_agent(tenant_id, agent_id):
            if not await self.store.promote(tenant_id, row.id):
                continue                                     # another worker has it, or it is gone
            told = await self._say(send, agent_id, "promoted", lang, client=row.client_label)
            if told is DeliveryState.NOT_SENT:
                if not await self.store.finish(tenant_id, row.id, status=UNREACHABLE):
                    return None                              # whoever ended it told them
                name = await self.wording.assistant(assistant_name, lang or self.wording.fallback_lang)
                await self._goodbye(send, row, "queue_expired_client", "queue_expired_client_paused", lang,
                                    name, await self._is_paused(paused, tenant_id))
                return None
            return await self._begun(replace(row, status=ACTIVE), told, send, lang)
        return None

    # ── the clocks ───────────────────────────────────────────────────────────────────────────────
    async def expire(self, *, queue_ttl_s: "Optional[float]", idle_ttl_s: "Optional[float]",
                     send_for: "Callable[[str], Awaitable[Optional[Sender]]]",
                     now: "Optional[float]" = None,
                     assistant_name_for: "Optional[Callable[[str], Awaitable[str]]]" = None,
                     language_for: "Optional[Callable[[str], Awaitable[str]]]" = None,
                     paused_for: "Optional[Callable[[str], Awaitable[bool]]]" = None,
                     times_for: "Optional[Callable[[str], Awaitable[tuple[int, int]]]]" = None
                     ) -> SweepOutcome:
        """End what waited too long, in every company, and call the next in line, whether it is an ending of
        this pass that made it their turn or an earlier one after which nobody was called (the notice did not
        go, the process died). One contact of a line is called per pass. An attendant whose notice was never
        accepted is told again; after five minutes of that the conversation is ended, and both are told.

        A contact in line for ``queue_ttl_s`` goes back to the agent. A conversation nobody touched for its
        company's own time (``times_for``, the ``(reminder, idle)`` minutes), or for ``idle_ttl_s`` without
        one, is ended, and both are told: only if nobody wrote since it was found silent. ``None`` leaves a
        clock out; zero or less is refused.

        Only the pass that ended a row says so, so it is safe to run in two processes. A company with no
        channel (``send_for`` answers ``None``) has its rows ended in silence. What fails in one company never
        stops the others."""
        t = self._now(now)
        queue_ttl_s, idle_ttl_s = _ttl(queue_ttl_s), _ttl(idle_ttl_s)
        fetch = idle_ttl_s if times_for is None else self.times.idle_min * 60
        changed = not_sent = called = 0
        answered: "set[tuple[str, str]]" = set()             # the lines this pass already called somebody from

        async def _call_next(row: Handoff, send: Sender, lang: str) -> Optional[Handoff]:
            answered.add((row.tenant_id, row.agent_id))
            return await self.promote_next(tenant_id=row.tenant_id, agent_id=row.agent_id, send=send, lang=lang,
                                           assistant_name=_of(assistant_name_for, row.tenant_id),
                                           paused=_of(paused_for, row.tenant_id))
        for row in await self.store.stale(now=t, queue_ttl_s=queue_ttl_s, idle_ttl_s=fetch):
            in_line = row.status == QUEUED
            if not in_line and row.announced_at is None:
                continue                                     # it did not begin: it is silent for another reason
            if not in_line and times_for is not None:
                _, idle = await self._times(times_for, row.tenant_id)
                if t - max(row.last_activity_at, row.created_at) < idle * 60:
                    continue
            ended = EXPIRED if in_line else EXPIRED_IDLE
            # From the state it was read in, and as silent as it was: a row in line may have been called
            # meanwhile, by the ending of another one in this very pass, and somebody may have written in an
            # active one while the clocks of its company were being read.
            if not await self.store.finish(row.tenant_id, row.id, status=ended, was=row.status,
                                           quiet_since=None if in_line else row.last_activity_at):
                continue                                     # somebody else changed it, and told them
            changed += 1
            send = await self._sender(send_for, row.tenant_id)
            if send is None:
                continue
            lang = await self.wording.language(_of(language_for, row.tenant_id))
            name = await self.wording.assistant(_of(assistant_name_for, row.tenant_id), lang)
            gone = await self._is_paused(_of(paused_for, row.tenant_id), row.tenant_id)
            if in_line:
                states = [await self._goodbye(send, row, "queue_expired_client",
                                              "queue_expired_client_paused", lang, name, gone)]
            else:
                states = [await self._say(send, row.agent_id, "idle_agent", lang, client=row.client_label),
                          await self._goodbye(send, row, "idle_client", "finished_client_paused", lang, name,
                                              gone)]
                await _call_next(row, send, lang)
            not_sent += states.count(DeliveryState.NOT_SENT)
        for row in await self.store.uncalled(called_before=t - _CALL_S):
            if (row.tenant_id, row.agent_id) in answered:
                continue
            given_up = row.status == ACTIVE and t - row.last_activity_at > _CALLED_FOR_S
            if given_up:
                at = self._now(None)                         # not while somebody is telling them
                if not (await self.store.call(row.tenant_id, row.id, at=at, called_before=at - _CALL_S)
                        and await self.store.finish(row.tenant_id, row.id, status=UNREACHABLE)):
                    continue
                changed += 1
            send = await self._sender(send_for, row.tenant_id)
            if send is None:
                continue
            lang = await self.wording.language(_of(language_for, row.tenant_id))
            if given_up:                                     # one of the notices may have arrived
                name = await self.wording.assistant(_of(assistant_name_for, row.tenant_id), lang)
                gone = await self._is_paused(_of(paused_for, row.tenant_id), row.tenant_id)
                not_sent += [await self._say(send, row.agent_id, "finished_agent", lang, client=row.client_label),
                             await self._goodbye(send, row, "queue_expired_client", "queue_expired_client_paused",
                                                 lang, name, gone)].count(DeliveryState.NOT_SENT)
            elif row.status == ACTIVE:
                called += await self._call_again(row, send, lang)
            else:
                called += await _call_next(row, send, lang) is not None
        return SweepOutcome(changed, not_sent, called)

    async def remind(self, *, send_for: "Callable[[str], Awaitable[Optional[Sender]]]",
                     now: "Optional[float]" = None, remind_after_s: "Optional[float]" = None,
                     language_for: "Optional[Callable[[str], Awaitable[str]]]" = None,
                     times_for: "Optional[Callable[[str], Awaitable[tuple[int, int]]]]" = None
                     ) -> SweepOutcome:
        """Remind the attendant of each silent conversation, ONCE in its life: a later message does not arm
        it again, and the reminder does not count as activity. A company with a reminder of 0 has none.
        ``remind_after_s`` is the clock without ``times_for``, the default of :class:`HandoffTimes` when it
        is not said.

        The conversation is read again right before the reminder: one that ended meanwhile, or in which somebody
        wrote, is not spoken of. The mark comes before the send, so two passes never remind twice. When the message certainly did not
        go the mark is taken back, and the next pass tries again; when nobody knows, it stays."""
        t = self._now(now)
        after = _ttl(remind_after_s) or self.times.reminder_default * 60
        changed = not_sent = 0
        for row in await self.store.stale(now=t, queue_ttl_s=None,
                                          idle_ttl_s=after if times_for is None else 60.0):
            if row.status != ACTIVE or row.announced_at is None:
                continue
            if times_for is not None:
                reminder, _ = await self._times(times_for, row.tenant_id)
                if reminder <= 0 or t - max(row.last_activity_at, row.created_at) < reminder * 60:
                    continue
            if any(d == SYSTEM_REMINDER for d, _ in await self.store.messages(row.tenant_id, row.id)):
                continue
            send = await self._sender(send_for, row.tenant_id)
            if send is None:
                continue
            lang = await self.wording.language(_of(language_for, row.tenant_id))
            late = self.options.mark_reminder_after_sending is True
            if not late and not await self.store.mark_reminded(row.tenant_id, row.id):
                continue
            # The rows were read before the clocks, the channel and the reminders of the others: this one may
            # have ended since, and the attendant be with somebody else.
            still = await self.store.active_by_id(row.tenant_id, row.id)
            if still is None or still.last_activity_at > row.last_activity_at:
                if not late:
                    await self.store.unmark_reminded(row.tenant_id, row.id)
                continue
            failed: Optional[Exception] = None
            try:
                state = await self._say(send, row.agent_id, "reminder", lang, client=row.client_label)
            except Exception as exc:  # noqa: BLE001 — raised below, once the mark is right
                state, failed = state_of_failure(type(exc), failure_status(exc)), without_text(exc)
            if state is DeliveryState.NOT_SENT and not late:
                await self.store.unmark_reminded(row.tenant_id, row.id)
            if failed is not None:
                raise failed
            if state is DeliveryState.NOT_SENT:
                not_sent += 1
                continue
            if late:
                await self.store.mark_reminded(row.tenant_id, row.id)
            logger.info("event=relay_reminder_sent tenant_sha=%s state=%s", self._sha(row.tenant_id),
                        state.value)
            changed += 1
        return SweepOutcome(changed, not_sent)

    # ── inside ───────────────────────────────────────────────────────────────────────────────────
    async def _say(self, send: Sender, to: str, key: str, lang: str, *, courtesy: bool = False, again: bool = False,
                   errors: "Optional[list[str]]" = None, thread: str = "", **fields: object) -> DeliveryState:
        side = "client" if key.endswith(("_client", "_client_paused")) else "agent"
        return await self._deliver(send, to, self.wording.say(key, lang, **fields), side, courtesy=courtesy,
                                   again=again, errors=errors, thread=thread)

    async def _deliver(self, send: Sender, to: str, text: str, side: str, *, courtesy: bool = False,
                       again: bool = False, errors: "Optional[list[str]]" = None,
                       thread: str = "") -> DeliveryState:
        """One message, and what became of it. An error is one of the four states like any other, and what is
        left to do still happens. With ``again`` the caller sends once more what certainly did not go, so that
        is no failure yet. ``errors`` gets the class of the error of what did not go. ``thread`` is the session
        of a contact (:data:`Sender`)."""
        state, error, failed, answer = await self._attempt(send, to, text, thread)
        if state is DeliveryState.NOT_SENT and again:
            return state
        if errors is not None and state is DeliveryState.NOT_SENT:
            errors.append(error)
        if failed is not None and self.options.raise_errors is True and not courtesy:
            raise failed
        # A sender that answers nothing leaves every message in doubt, and a line for each would say nothing.
        if error != "none" or state is DeliveryState.NOT_SENT or (
                state is DeliveryState.UNKNOWN and answer is not None):
            logger.warning("event=relay_send_failed to=%s state=%s error=%s to_sha=%s", side, state.value,
                           error, self._sha(to))
        return state

    @staticmethod
    async def _attempt(send: Sender, to: str, text: str,
                       thread: str) -> "tuple[DeliveryState, str, Optional[Exception], Any]":
        """The state of one send, the class of its error or ``none``, the error with no text, the answer."""
        try:
            on_thread = getattr(send, "on_thread", None) if thread else None
            answer = await (on_thread(to, text, thread) if callable(on_thread) else send(to, text))
            return state_of(answer), "none", None, answer
        except Exception as exc:  # noqa: BLE001 — whoever asks reads the state
            return state_of_failure(type(exc), failure_status(exc)), type(exc).__name__, without_text(exc), None

    async def _goodbye(self, send: Sender, row: Handoff, key: str, paused_key: str, lang: str, name: str,
                       paused: bool) -> DeliveryState:
        if paused:
            return await self._say(send, row.client_id, paused_key, lang, thread=row.session_id)
        return await self._say(send, row.client_id, key, lang, thread=row.session_id, assistant=name)

    async def _is_paused(self, paused: "Optional[Callable[[], Awaitable[bool]]]", tenant_id: str) -> bool:
        if paused is None:
            return False
        ask = paused

        async def _read() -> bool:
            return bool(await ask())
        known, gone = await self._ask("paused", tenant_id, _read)
        return gone if known else True                       # not knowing who answers next, nobody is promised

    async def _times(self, times_for: "Callable[[str], Awaitable[tuple[int, int]]]",
                     tenant_id: str) -> "tuple[int, int]":
        async def _read() -> "tuple[Any, Any]":
            reminder, idle = await times_for(tenant_id)
            return reminder, idle
        known, clocks = await self._ask("times", tenant_id, _read)
        return self.times.read(*(clocks if known else (None, None)))      # unreadable: the defaults

    async def _sender(self, send_for: "Callable[[str], Awaitable[Optional[Sender]]]",
                      tenant_id: str) -> Optional[Sender]:
        _, send = await self._ask("send_for", tenant_id, lambda: send_for(tenant_id))
        return send                                    # one company with no channel never stops the others

    async def _ask(self, hook: str, tenant_id: str,
                   call: "Callable[[], Awaitable[Any]]") -> "tuple[bool, Any]":
        """What a reader or a hook of the host answers: ``(True, answer)``, or ``(False, None)`` when it
        failed, and the class of the error is logged."""
        try:
            return True, await call()
        except Exception as exc:  # noqa: BLE001 — see above
            error, failed = type(exc).__name__, without_text(exc)
        if self.options.raise_errors is True:
            raise failed
        logger.warning("event=relay_hook_failed hook=%s tenant_sha=%s error=%s", hook,
                       self._sha(tenant_id), error)
        return False, None

    def _now(self, now: "Optional[float]") -> float:
        return _moment(self._clock() if now is None else now)

    def _sha(self, value: Any) -> str:
        return digest_of(self._digest, value)


def _moment(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("a moment is a finite number")
    return value


def _ttl(value: "Optional[float]") -> "Optional[float]":
    """A clock in seconds, or ``None`` for no clock. Nothing else turns one off."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not (
            math.isfinite(value) and value > 0):
        raise ValueError("a clock is a number of seconds above zero, or None for no clock")
    return value


def _of(reader: "Optional[Callable[[str], Awaitable[Any]]]",
        tenant_id: str) -> "Optional[Callable[[], Awaitable[Any]]]":
    """A reader per company, as the one of this company."""
    if reader is None:
        return None

    async def _read() -> Any:
        return await reader(tenant_id)
    return _read
