"""
cogno_gateway.relay.send_ledger — a person of the team answers from their own phone, and the agent waits.

When somebody of a company answers a 1:1 conversation from the phone the channel is paired with, the
agent must stop talking in it for a while. Two questions follow, and this module keeps what answers them,
in a Redis the host injects:

* **was that message ours?** The provider may echo what the host itself sent.
  :class:`SendLedgerChannel` wraps a channel and writes, around every send, a ``sending`` mark and the ids
  the provider gave; :meth:`SendLedger.classify` reads them and says ``host``, ``team`` or ``uncertain``
  (:func:`classify_own`). Uncertain never pauses: silencing the agent over its own reply is worse than
  talking once over the team.
* **may the agent talk now?** :meth:`SendLedger.record_team_message` starts the pause and keeps the team's
  recent lines; :meth:`SendLedger.pause_state` says whether one is live. What the contact writes meanwhile
  is held (:meth:`SendLedger.hold`) and taken back, once, when the pause ends (:meth:`SendLedger.claim`).

**A store that does not answer is an answer of its own.** Every reading has a third state
(``UNKNOWN``, or ``None`` for a list): "not paused" and "nobody could tell" are different facts, and only
the caller knows which mistake is worse for it. :func:`agent_may_answer` turns a state into the decision,
and the caller has to say what a doubt means: neither reading is safe for everybody.

**What is atomic.** The end of a send records its ids and takes it out of the count in one script, and
whose message it was is read in one script too: with two sends to one conversation, the one that ends never
clears the mark of the other, and an echo never falls between the two halves of an ending. Holding a message
reads the pause and stores the line in one script, so there is no moment between the two. Taking the held
lines back is one script too, so two sweepers never answer the same message twice, and so is forgetting them:
what the contact writes at that moment is either forgotten with the rest or kept and still due. A recorded reply
moves the pause and the line together, and a message the provider delivers again is stored once.

**Which server.** The scripts are plain ``EVAL`` with ``SET … EX``: a Redis from 2.6.12 on, or a server that
speaks the same commands. NOT a cluster: a script touches keys of more than one family, and a cluster puts them
in different slots and refuses it, which every method here would report as a store that is down.

**What rests in Redis.** The words of a team member and of a contact, for the times of
:class:`LedgerSettings` and no longer, each line and each list cut to its limits. A log line has the
operation, an exception's class and the tenant's digest: never a word, a number or an id of a message.
"""

from __future__ import annotations

import logging
import math
import re
import time
from dataclasses import dataclass, field, fields
from enum import Enum
from typing import Any, Awaitable, Callable, Optional

from cogno_gateway.failure import without_text
from cogno_gateway.relay._log import Digest, digest_of

__all__ = [
    "ClaimedLines",
    "HoldState",
    "LedgerFamilies",
    "LedgerSettings",
    "OWN_FROM_HOST",
    "OWN_FROM_TEAM",
    "OWN_UNCERTAIN",
    "PauseState",
    "RecordState",
    "SendLedger",
    "SendLedgerChannel",
    "WrapResult",
    "WrapState",
    "agent_may_answer",
    "classify_own",
    "wrap_channel",
]

logger = logging.getLogger(__name__)

#: ``(channel, sender) -> the canonical form of that sender``. The number a host sent to and the address
#: the provider echoes back are written differently, and both have to land on one key.
Canonical = Callable[[str, str], str]

#: What :func:`classify_own` answers. Closed set.
OWN_FROM_HOST = "host"
OWN_UNCERTAIN = "uncertain"
OWN_FROM_TEAM = "team"

_FAMILY = re.compile(r"[a-z][a-z0-9_]{0,31}", re.ASCII)
#: The longest provider message id that is kept. Two ids that differ only after it are one.
_MAX_ID_CHARS = 512


class _Named(Enum):
    """A state that has to be compared by name. Testing it as a yes or a no would read a doubt as one of
    the two, so it raises instead."""

    def __bool__(self) -> bool:
        raise TypeError(f"compare the {type(self).__name__} by name: a doubt is neither yes nor no")


class PauseState(_Named):
    """Is a person of the team talking in this conversation?"""

    PAUSED = "paused"
    CLEAR = "clear"
    UNKNOWN = "unknown"


class HoldState(_Named):
    """What became of a message the contact wrote. ``HELD``: kept, no turn runs now. ``CLEAR``: no pause,
    nothing was kept. ``UNKNOWN``: the store did not answer, and the message may or may not be kept."""

    HELD = "held"
    CLEAR = "clear"
    UNKNOWN = "unknown"


class RecordState(_Named):
    """What became of a team reply. ``REPEAT``: the provider delivered it again, and it was already kept."""

    NEW = "new"
    REPEAT = "repeat"
    UNKNOWN = "unknown"


class WrapState(_Named):
    """Is this channel's ledger being written? ``NO_STORE`` is an armed company whose ledger has nowhere to
    be written: the channel sends as before, and an echo of its own sends cannot be recognised."""

    RECORDING = "recording"
    OFF = "off"
    NO_STORE = "no_store"


def agent_may_answer(state: "PauseState | HoldState", *, when_unknown: bool) -> bool:
    """May the agent talk in this conversation? Yes when no pause is live, no when one is.

    ``when_unknown`` is the answer for a store that did not say, and it has no default because each one has
    a cost only the host can weigh. ``False``: the agent stays silent, and while the store is down it is
    silent in EVERY conversation of every company, most of which nobody of the team is answering.
    ``True``: every contact is still answered, and in the few conversations somebody of the team did take,
    the agent may talk over them. Anything that is not the literal ``True`` or ``False`` raises
    ``TypeError``."""
    if when_unknown is not True and when_unknown is not False:
        raise TypeError("when_unknown is True or False, and the host has to say which")
    if state is PauseState.CLEAR or state is HoldState.CLEAR:
        return True
    if state is PauseState.UNKNOWN or state is HoldState.UNKNOWN:
        return when_unknown
    return False


@dataclass(frozen=True)
class LedgerFamilies:
    """The first word of each family of keys. A key is ``<family>:<tenant>:<channel>[:<kind>]:<id>``, so
    everything one company left is found under ``<family>:<tenant>:``, and whoever erases a company or a
    person has five families to go through."""

    sent: str = "relay_sent"
    pause: str = "relay_pause"
    lines: str = "relay_lines"
    held: str = "relay_held"
    due: str = "relay_due"

    def __post_init__(self) -> None:
        names = [getattr(self, f.name) for f in fields(self)]
        if not all(isinstance(n, str) and _FAMILY.fullmatch(n) for n in names):
            raise ValueError("a key family is a lower-case word of up to 32 letters, digits and _")
        if len(set(names)) != len(names):
            raise ValueError("two key families have the same name")


@dataclass(frozen=True)
class LedgerSettings:
    """How long each thing lives, in seconds, and how much of it is kept. Every one is the host's to say.

    ``sent_id_s`` how long the id of a sent message is remembered, long enough to catch its echo.
    ``sending_s`` how long a send with no id (in flight, failed) keeps the conversation uncertain. It has to
    be longer than the longest send: a mark that ends before it does leaves the echo to look like the team's.
    ``pause_s`` how long the agent waits after each message of the team.
    ``lines_s`` how long the team's lines are kept, line by line. ``lines_max``/``line_chars`` how many and
    how long. ``held_s`` how long a contact's message waits for the pause to end; past it the message is
    dropped, not answered late. ``held_max``/``held_chars`` how many and how long. ``retry_s`` how far a
    sweep that finds the pause still live puts the conversation off."""

    sent_id_s: int
    sending_s: int
    pause_s: int
    lines_s: int
    lines_max: int
    line_chars: int
    held_s: int
    held_max: int
    held_chars: int
    retry_s: int

    def __post_init__(self) -> None:
        for f in fields(self):
            value = getattr(self, f.name)
            if not isinstance(value, int) or isinstance(value, bool) or not 0 < value <= 10 ** 9:
                raise ValueError(f"{f.name} must be a whole number above zero")


@dataclass(frozen=True)
class ClaimedLines:
    """What :meth:`SendLedger.claim` took back. ``known=False``: the store did not answer, so there may be
    lines waiting, or lines that were taken out and never arrived here. ``lines`` is empty when there is
    nothing to answer now, whether the pause is still live or another sweep took them first."""

    known: bool
    lines: "tuple[str, ...]" = field(default=(), repr=False)


def classify_own(*, id_recorded: bool, sending_active: bool) -> str:
    """Whose message was it? An id the ledger recorded is the host's own; otherwise, while a send is in
    flight or one just ended with no id, nobody can tell; otherwise a person of the team wrote it."""
    if id_recorded:
        return OWN_FROM_HOST
    if sending_active:
        return OWN_UNCERTAIN
    return OWN_FROM_TEAM


def _seconds(value: Any, name: str) -> float:
    """A moment, as a number a sorted set can hold."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    return float(value)


def _message_id(value: Any) -> str:
    """A provider's message id as the ledger writes it: on one field (a tab separates it from the line it
    came with) and never longer than :data:`_MAX_ID_CHARS`."""
    return str(value or "").replace("\t", " ")[:_MAX_ID_CHARS]


def _texts(raw: Any) -> "list[str]":
    return [i.decode() if isinstance(i, (bytes, bytearray)) else str(i) for i in raw or []]


class SendLedger:
    """The ledger of one Redis. ``redis`` is an async client; ``canonical`` is the host's one definition of
    a sender (:data:`Canonical`); ``digest`` makes the tenant's digest for a log line (``-`` without one).

    A blank tenant, channel or conversation raises ``ValueError``: every one of them would be a key that
    conversations of different people share. So does a tenant or a channel with a ``:``, which is what
    separates one company's keys from another's."""

    def __init__(self, redis: Any, settings: LedgerSettings, *, canonical: Canonical,
                 families: LedgerFamilies = LedgerFamilies(), digest: Optional[Digest] = None,
                 clock: Callable[[], float] = time.time) -> None:
        self._redis = redis
        self.settings = settings
        self.families = families
        self._canonical = canonical
        self._digest = digest
        self._clock = clock
        # Each script names its family in a comment, so a line of the server's own slow log, or a test
        # double, can tell which one ran. The name is a checked word (LedgerFamilies), never free text.
        self._mark_script = _MARK_SENDING.replace("$FAMILY", families.sent)
        self._end_script = _END_SEND.replace("$FAMILY", families.sent)
        self._whose_script = _WHOSE.replace("$FAMILY", families.sent)
        self._record_script = _RECORD_TEAM.replace("$FAMILY", families.lines)
        self._hold_script = _HOLD.replace("$FAMILY", families.held)
        self._claim_script = _CLAIM.replace("$FAMILY", families.held)
        self._drop_script = _DROP.replace("$FAMILY", families.held)

    # ── keys ─────────────────────────────────────────────────────────────────────────────────────
    def conversation(self, channel: str, conv: str) -> str:
        """The canonical form of ``conv``, the one every key is written and read by."""
        found = str(self._canonical(channel, conv) or "")
        if not found.strip():
            raise ValueError("a conversation needs an id")
        return found

    def _key(self, family: str, tenant_id: str, channel: str, *rest: str) -> str:
        for value, what in ((tenant_id, "tenant"), (channel, "channel")):
            if not isinstance(value, str) or not value.strip() or ":" in value:
                raise ValueError(f"a ledger key needs a {what} with no ':' in it")
        return ":".join((family, tenant_id, channel.lower(), *rest))

    def sent_id_key(self, tenant_id: str, channel: str, message_id: str) -> str:
        """Where the id of ONE sent message is recorded."""
        return self._key(self.families.sent, tenant_id, channel, "id", _message_id(message_id))

    def sending_key(self, tenant_id: str, channel: str, conv: str) -> str:
        """Where the sends in flight in a conversation are counted."""
        return self._key(self.families.sent, tenant_id, channel, "send",
                         self.conversation(channel, conv))

    def failed_key(self, tenant_id: str, channel: str, conv: str) -> str:
        """Where a send that ended with no id leaves its mark."""
        return self._key(self.families.sent, tenant_id, channel, "fail",
                         self.conversation(channel, conv))

    def pause_key(self, tenant_id: str, channel: str, conv: str) -> str:
        """Where the pause of a conversation is."""
        return self._key(self.families.pause, tenant_id, channel, self.conversation(channel, conv))

    def lines_key(self, tenant_id: str, channel: str, conv: str) -> str:
        """Where the team's recent lines are."""
        return self._key(self.families.lines, tenant_id, channel, self.conversation(channel, conv))

    def held_key(self, tenant_id: str, channel: str, conv: str) -> str:
        """Where the contact's held lines are."""
        return self._key(self.families.held, tenant_id, channel, self.conversation(channel, conv))

    def due_key(self, tenant_id: str, channel: str) -> str:
        """The index of a channel's held conversations, by when each is due."""
        return self._key(self.families.due, tenant_id, channel)

    # ── whose message was it ─────────────────────────────────────────────────────────────────────
    async def classify(self, tenant_id: str, channel: str, conv: str, message_id: str) -> str:
        """Whose message this is (:func:`classify_own`), for one the provider says left this account. A
        store that does not answer is ``uncertain``: a message that may be the host's own never pauses."""
        keys = (self.sent_id_key(tenant_id, channel, message_id),
                self.sending_key(tenant_id, channel, conv), self.failed_key(tenant_id, channel, conv))
        try:
            recorded, sending = await self._redis.eval(self._whose_script, 3, *keys)
            return classify_own(id_recorded=bool(message_id) and int(recorded) > 0,
                                sending_active=int(sending) > 0)
        except Exception as exc:  # noqa: BLE001 — a store that is down pauses nobody
            self._failed("classify", tenant_id, type(exc).__name__)
            return OWN_UNCERTAIN

    async def send_started(self, tenant_id: str, channel: str, conv: str) -> bool:
        """Count one send in flight. The count and its time to live are one script: a crash between the two
        would leave a count that never expires, and a conversation uncertain for good. ``False`` when it was
        not counted, or nobody knows, and then its end is told so (``counted``)."""
        return await self._write("mark", tenant_id, lambda: self._redis.eval(
            self._mark_script, 1, self.sending_key(tenant_id, channel, conv),
            str(self.settings.sending_s)))

    async def send_named(self, tenant_id: str, channel: str, conv: str, ids: "list[str]", *,
                         counted: bool = True) -> bool:
        """The provider named the message: remember its ids, and one send less is in flight. With
        ``counted=False`` the count is another send's, and stays."""
        return await self._end("record", tenant_id, channel, conv, ids, counted, 0)

    async def send_unnamed(self, tenant_id: str, channel: str, conv: str, *, counted: bool = True) -> bool:
        """The send ended with no id: one less in flight, and the conversation stays uncertain for
        ``sending_s`` from now. A later send does not refresh that mark."""
        return await self._end("unnamed", tenant_id, channel, conv, [], counted, self.settings.sending_s)

    async def _end(self, op: str, tenant_id: str, channel: str, conv: str, ids: "list[str]", counted: bool,
                   doubt_s: int) -> bool:
        keys = [self.sending_key(tenant_id, channel, conv), self.failed_key(tenant_id, channel, conv),
                *(self.sent_id_key(tenant_id, channel, mid) for mid in ids if mid)]
        return await self._write(op, tenant_id, lambda: self._redis.eval(
            self._end_script, len(keys), *keys, "0" if counted is False else "1", str(doubt_s),
            str(self.settings.sent_id_s)))

    # ── the pause, and what the team said ────────────────────────────────────────────────────────
    async def record_team_message(self, tenant_id: str, channel: str, conv: str, *, line: str,
                                  message_id: str = "",
                                  pause_s: Optional[float] = None) -> RecordState:
        """Keep one reply of the team and start the pause, in one script.

        ``pause_s`` is what is LEFT of the pause: a reply that arrives four minutes late pauses for what
        remains, not from the beginning. It is never more than the ``pause_s`` of the settings and never
        less than one second, and a pause already longer than it is not shortened. ``line`` is cut to
        ``line_chars`` and then ends in ``…``, so whoever reads it sees the cut."""
        left = (self.settings.pause_s if pause_s is None
                else max(1, min(int(_seconds(pause_s, "pause_s")), self.settings.pause_s)))
        keys = (self.pause_key(tenant_id, channel, conv), self.lines_key(tenant_id, channel, conv))
        now = _seconds(self._clock(), "the clock")
        text = line or ""
        if len(text) > self.settings.line_chars:
            text = text[:self.settings.line_chars - 1] + "…"
        try:
            added = await self._redis.eval(
                self._record_script, 2, *keys,
                str(now), str(left), str(now), f"{_message_id(message_id)}\t{text}",
                str(now - self.settings.lines_s), str(-(self.settings.lines_max + 1)),
                str(self.settings.lines_s))
            return RecordState.NEW if int(added or 0) else RecordState.REPEAT
        except Exception as exc:  # noqa: BLE001 — a store that is down is said, never raised
            self._failed("record_team", tenant_id, type(exc).__name__)
            return RecordState.UNKNOWN

    async def team_lines(self, tenant_id: str, channel: str, conv: str) -> "Optional[list[str]]":
        """What the team wrote in the last ``lines_s`` seconds, oldest first, or ``None`` when the store
        did not answer. A file sent with no caption is an empty line. The window is applied here, line by
        line: a line older than it is left out even when a later one kept the key alive."""
        key = self.lines_key(tenant_id, channel, conv)
        now = _seconds(self._clock(), "the clock")
        try:
            raw = await self._redis.zrangebyscore(key, now - self.settings.lines_s, "+inf")
            return [s.split("\t", 1)[1] if "\t" in s else s for s in _texts(raw)]
        except Exception as exc:  # noqa: BLE001 — see above
            self._failed("read_lines", tenant_id, type(exc).__name__)
            return None

    async def pause_state(self, tenant_id: str, channel: str, conv: str) -> PauseState:
        """Is a pause live in this conversation right now?"""
        key = self.pause_key(tenant_id, channel, conv)
        try:
            return PauseState.PAUSED if await self._redis.exists(key) else PauseState.CLEAR
        except Exception as exc:  # noqa: BLE001 — see above
            self._failed("pause_state", tenant_id, type(exc).__name__)
            return PauseState.UNKNOWN

    # ── the contact's message, held and taken back ───────────────────────────────────────────────
    async def hold(self, tenant_id: str, channel: str, conv: str, *, line: str,
                   now: float) -> HoldState:
        """Keep one message of the contact IF the conversation is paused, in one script. ``HELD`` means no
        turn runs now: the sweep answers it when the pause ends."""
        due = _seconds(now, "now")
        member = self.conversation(channel, conv)
        keys = (self.pause_key(tenant_id, channel, conv), self.held_key(tenant_id, channel, conv),
                self.due_key(tenant_id, channel))
        try:
            held = await self._redis.eval(
                self._hold_script, 3, *keys, (line or "")[:self.settings.held_chars], member,
                str(due), str(self.settings.held_s), str(self.settings.held_max))
            return HoldState.HELD if int(held or 0) else HoldState.CLEAR
        except Exception as exc:  # noqa: BLE001 — see above
            self._failed("hold", tenant_id, type(exc).__name__)
            return HoldState.UNKNOWN

    async def claim(self, tenant_id: str, channel: str, conv: str, *, now: float,
                    ignore_pause: bool = False) -> ClaimedLines:
        """Take the held lines back, in one script: of two sweeps that race, one gets them and the other
        gets none. While the pause is live nothing is taken and the conversation is put off by ``retry_s``.
        ``ignore_pause=True`` takes them whatever the pause says, for a host that switched the pause off
        and still has messages waiting."""
        later = _seconds(now, "now") + self.settings.retry_s
        member = self.conversation(channel, conv)
        keys = (self.pause_key(tenant_id, channel, conv), self.held_key(tenant_id, channel, conv),
                self.due_key(tenant_id, channel))
        try:
            raw = await self._redis.eval(self._claim_script, 3, *keys, member, str(later),
                                         "1" if ignore_pause is True else "0")
            return ClaimedLines(True, tuple(_texts(raw)))
        except Exception as exc:  # noqa: BLE001 — see above
            self._failed("claim", tenant_id, type(exc).__name__)
            return ClaimedLines(False)

    async def due_conversations(self, tenant_id: str, channel: str, *,
                                now: float) -> "Optional[list[str]]":
        """The conversations whose held message is due, oldest first; ``None`` when the store did not
        answer."""
        key, until = self.due_key(tenant_id, channel), _seconds(now, "now")
        try:
            return _texts(await self._redis.zrangebyscore(key, "-inf", until))
        except Exception as exc:  # noqa: BLE001 — see above
            self._failed("due", tenant_id, type(exc).__name__)
            return None

    async def drop_held(self, tenant_id: str, channel: str, conv: str) -> bool:
        """The team answered: forget what the contact was waiting an answer to, in one script. ``False`` when
        the store did not answer, and the message may still be answered later."""
        return await self._write("drop_held", tenant_id, lambda: self._redis.eval(
            self._drop_script, 2, self.held_key(tenant_id, channel, conv), self.due_key(tenant_id, channel),
            self.conversation(channel, conv)))

    # ── the store that does not answer ───────────────────────────────────────────────────────────
    async def _write(self, op: str, tenant_id: str, write: "Callable[[], Awaitable[Any]]") -> bool:
        try:
            await write()
            return True
        except Exception as exc:  # noqa: BLE001 — a ledger write never costs a send
            self._failed(op, tenant_id, type(exc).__name__)
            return False

    def _failed(self, op: str, tenant_id: str, error: str) -> None:
        logger.warning("event=ledger_store_failed op=%s tenant_sha=%s error=%s", op,
                       digest_of(self._digest, tenant_id), error)


class SendLedgerChannel:
    """A channel that writes each of its sends in the ledger. Everything but :meth:`send` is the wrapped
    channel's own, and :meth:`send` returns what that channel returned: a ledger write that fails is
    logged, and the message goes out."""

    def __init__(self, inner: Any, *, ledger: SendLedger, tenant_id: str) -> None:
        if not str(tenant_id or "").strip():
            raise ValueError("a ledger channel needs a tenant")
        self._inner = inner
        self._ledger = ledger
        self._tenant_id = tenant_id

    def __getattr__(self, name: str) -> Any:
        # Reached only when the normal lookup fails, so it never hides ``send``. ``_inner`` itself gets
        # here only before ``__init__`` ran (a copy, a pickle), and asking for it again would not end.
        if name == "_inner":
            raise AttributeError(name)
        return getattr(self._inner, name)

    async def send(self, recipient: str, message: Any) -> Any:
        """Send through the wrapped channel, with the ledger written before and after. A reaction is no
        message anybody could take for the team's, so it leaves no mark. What the channel raises is raised
        again by its class, its answer and its status (:func:`cogno_gateway.failure.without_text`)."""
        if getattr(message, "reaction", None):
            return await self._inner.send(recipient, message)
        where = (self._tenant_id, str(getattr(self._inner, "name", "") or ""), str(recipient or ""))
        counted = await self._ledger.send_started(*where)
        result: Any = None
        failed: Optional[Exception] = None
        try:
            result = await self._inner.send(recipient, message)
        except Exception as exc:  # noqa: BLE001 — raised below, once this handler has ended
            failed = without_text(exc)
        if failed is not None:
            await self._ledger.send_unnamed(*where, counted=counted)
            raise failed
        ids = [str(i) for i in (getattr(result, "message_ids", None) or []) if i]
        if bool(getattr(result, "ok", False)) and ids:
            await self._ledger.send_named(*where, ids, counted=counted)
        else:
            await self._ledger.send_unnamed(*where, counted=counted)
        return result


@dataclass(frozen=True)
class WrapResult:
    """The channel to register, and whether its ledger is being written."""

    channel: Any
    state: WrapState


def wrap_channel(inner: Any, *, ledger: Optional[SendLedger], tenant_id: str, armed: bool,
                 echoes: "Callable[[str], bool]") -> WrapResult:
    """``inner`` with its sends written in the ledger, when the company is ``armed`` and the channel is one
    whose provider echoes what the paired phone writes (``echoes(channel_name)``); ``inner`` itself
    otherwise, with no call to the store.

    ``armed`` is the literal ``True``. An armed company with no ledger gets ``inner`` and
    :attr:`WrapState.NO_STORE`: its messages go out, and the host knows that nothing tells them apart from
    the team's."""
    name = str(getattr(inner, "name", "") or "")
    if armed is not True or not echoes(name):
        return WrapResult(inner, WrapState.OFF)
    if ledger is None:
        logger.warning("event=ledger_not_recording reason=no_store")
        return WrapResult(inner, WrapState.NO_STORE)
    return WrapResult(SendLedgerChannel(inner, ledger=ledger, tenant_id=tenant_id), WrapState.RECORDING)


# ── the scripts ──────────────────────────────────────────────────────────────────────────────────
#: KEYS: the count of sends in flight. ARGV: its time to live.
_MARK_SENDING = """
-- $FAMILY:MARK
redis.call('INCR', KEYS[1])
redis.call('EXPIRE', KEYS[1], tonumber(ARGV[1]))
return 1
"""

#: KEYS: the count of sends in flight, the mark of one that ended with no id, the ids this one was given.
#: ARGV: whether its start was counted, how long the mark lives (0 for none), how long an id does. A counter
#: and not a flag: of two sends that overlap, the first to end leaves the other's mark.
_END_SEND = """
-- $FAMILY:END
for i = 3, #KEYS do redis.call('SET', KEYS[i], '1', 'EX', tonumber(ARGV[3])) end
if tonumber(ARGV[2]) > 0 then redis.call('SET', KEYS[2], '1', 'EX', tonumber(ARGV[2])) end
if ARGV[1] == '1' and redis.call('EXISTS', KEYS[1]) == 1 and redis.call('DECR', KEYS[1]) <= 0 then
    redis.call('DEL', KEYS[1])
end
return 1
"""

#: KEYS: an id, the count of sends in flight, the mark of one that ended with no id. Answers whether the id
#: is recorded and whether any send may still be unnamed.
_WHOSE = """
-- $FAMILY:WHOSE
local sending = 0
if tonumber(redis.call('GET', KEYS[2]) or '0') > 0 or redis.call('EXISTS', KEYS[3]) == 1 then sending = 1 end
return {redis.call('EXISTS', KEYS[1]), sending}
"""

#: KEYS: pause, lines (a sorted set, by when each was written). ARGV: pause value, pause seconds, now,
#: member, the oldest moment kept, minus one more than the lines kept, the lines' time to live. A message
#: delivered again is the same member with a new score, never a second line.
_RECORD_TEAM = """
-- $FAMILY:RECORD
if redis.call('TTL', KEYS[1]) < tonumber(ARGV[2]) then
    redis.call('SET', KEYS[1], ARGV[1], 'EX', tonumber(ARGV[2]))
end
local added = redis.call('ZADD', KEYS[2], tonumber(ARGV[3]), ARGV[4])
redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', tonumber(ARGV[5]))
redis.call('ZREMRANGEBYRANK', KEYS[2], 0, tonumber(ARGV[6]))
redis.call('EXPIRE', KEYS[2], tonumber(ARGV[7]))
return added
"""

#: KEYS: pause, held lines, due index. ARGV: line, conversation, due, time to live, lines kept.
_HOLD = """
-- $FAMILY:HOLD
if redis.call('EXISTS', KEYS[1]) == 0 then return 0 end
redis.call('RPUSH', KEYS[2], ARGV[1])
redis.call('LTRIM', KEYS[2], -tonumber(ARGV[5]), -1)
redis.call('EXPIRE', KEYS[2], tonumber(ARGV[4]))
redis.call('ZADD', KEYS[3], tonumber(ARGV[3]), ARGV[2])
redis.call('EXPIRE', KEYS[3], tonumber(ARGV[4]))
return 1
"""

#: KEYS: pause, held lines, due index. ARGV: conversation, the next due, whether the pause is ignored. Only an
#: entry that is there is put off: a new one would be of nothing that is held, in an index with no time to live.
#: ``ZADD … XX`` says the same from Redis 3.0.2 on, and this script runs before it.
_CLAIM = """
-- $FAMILY:CLAIM
if ARGV[3] == '0' and redis.call('EXISTS', KEYS[1]) == 1 then
    if redis.call('ZSCORE', KEYS[3], ARGV[1]) then
        redis.call('ZADD', KEYS[3], tonumber(ARGV[2]), ARGV[1])
    end
    return {}
end
local lines = redis.call('LRANGE', KEYS[2], 0, -1)
redis.call('DEL', KEYS[2])
redis.call('ZREM', KEYS[3], ARGV[1])
return lines
"""

#: KEYS: held lines, due index. ARGV: conversation. In one step, because a line held between the two would be
#: kept and never due.
_DROP = """
-- $FAMILY:DROP
redis.call('DEL', KEYS[1])
redis.call('ZREM', KEYS[2], ARGV[1])
return 1
"""
