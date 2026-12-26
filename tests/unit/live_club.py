"""One allotment club, its room and its bot, played line by line over a store in memory, and an event loop whose
time is virtual: a wait moves it on instead of lasting."""

from __future__ import annotations

import asyncio
import selectors
from types import SimpleNamespace

from cogno_gateway.groups.registry import Group
from cogno_gateway.rooms.buffer import InMemoryRoomBuffer, RoomLine
from cogno_gateway.rooms.history import HistoryReadLimits, InMemoryGroupHistoryStore, KeepingRoomBuffer
from cogno_gateway.rooms.live.brakes import Brakes, RedisMarks
from cogno_gateway.rooms.live.modes import Faces
from cogno_gateway.rooms.live.turn import Unasked
from cogno_gateway.types import InboundMessage, SendResult
from tests.unit.live_fakes import FAMILIES, LIVE, READER, ROOM, LiveRedis, live_keys
from tests.unit.rooms_fakes import Clock, digits_only, limits

QUESTION = "alguém sabe a que horas abre o portão?"
CHAT = "o tomate cereja também pegou bem"


# ── the time ──────────────────────────────────────────────────────────────────────────────────────
class _Selector(selectors.DefaultSelector):
    def select(self, timeout=None):
        if timeout:
            self.loop.now += timeout
        return super().select(0)


class VirtualLoop(asyncio.SelectorEventLoop):
    def __init__(self):
        self.now = 1000.0
        selector = _Selector()
        super().__init__(selector)
        selector.loop = self

    def time(self):
        return self.now


def play(scenario):
    """Run ``scenario(loop)`` on the virtual clock, and leave no task behind."""
    loop = VirtualLoop()
    try:
        out = loop.run_until_complete(scenario(loop))
        left = asyncio.all_tasks(loop)
        for task in left:
            task.cancel()
        if left:
            loop.run_until_complete(asyncio.wait(left))
        return out
    finally:
        loop.close()


# ── the room ──────────────────────────────────────────────────────────────────────────────────────
PEOPLE = {"11": "Norberto Quina", "12": "Zuleica Prado", "13": "Ivonete Brás"}


class Club:
    """One allotment club, its room and its bot «Folha». What the host gives is an attribute, so that a test
    changes the one thing it is about; ``ran`` and ``said`` are the turns that ran and the texts that left."""

    def __init__(self, *, tenant: str = "club", redis: "LiveRedis | None" = None, **unasked) -> None:
        self.clock = redis.clock if redis is not None else Clock()
        self.redis = LiveRedis(self.clock) if redis is None else redis
        self.tenant = tenant
        self.history = InMemoryGroupHistoryStore(canonical_person=digits_only, loaded_prefix="exp:")
        self.history.set_room_switch(tenant, "whatsapp", ROOM[2], True)
        for person, label in PEOPLE.items():
            self.history.set_person(tenant, person, label)
        self.keys = live_keys()
        self.inner = InMemoryRoomBuffer(keys=self.keys, clock=self.clock,
                                        limits=limits(lines=8, lines_ttl_s=9000, line_chars=300))
        self.buffer = KeepingRoomBuffer(self.inner, self.history, enabled=lambda: True, redact=lambda t: t,
                                        max_chars=300, clock=self.clock)
        self.group = self.row()
        self.on = Faces(answering=True, asking=True)
        self.names = ["Folha", "auxiliar"]
        self.reply = SimpleNamespace(reply="O portão abre às sete.", stop_reason="done", persona_id="FOLHA")
        self.during = None
        self.sends = True
        self.count = 0
        self.ran: list = []
        self.said: "list[str]" = []
        self.brakes = Brakes(RedisMarks(self.redis), keys=self.keys, families=FAMILIES, limits=LIVE,
                             clock=self.clock)
        self.unasked = self.wire(**unasked)

    def wire(self, **changed) -> Unasked:
        async def faces(tenant_id, persona_id):
            return self.on

        async def bot_names(tenant_id, persona_id):
            return self.names

        given = dict(brakes=self.brakes, buffer=self.buffer, reader=READER, faces=faces, bot_names=bot_names,
                     session_prefix=lambda t, c, r: f"{t}:{c}:g:{r}:", quiet_hours=None,
                     history=HistoryReadLimits(days=5, lines=20, chars=900, bot_days=9, bot_lines=50),
                     row=lambda ln: f"{ln.author_label}: {ln.text}", repeats=lambda text, lines: False,
                     sayable_stops=("done",), known_stops=("blocked",), bot_label="auxiliar",
                     clock=self.clock)
        self.unasked = Unasked(**{**given, **changed})
        return self.unasked

    def row(self, **changed) -> Group:
        return Group(**{**dict(tenant_id=self.tenant, group_id=ROOM[2], enabled=True, persona_id="FOLHA",
                               daily_budget_set=True, daily_budget_brl=2.0, chatty=True, keep_history=True),
                        **changed})

    def message(self, text, author="11", **more) -> "tuple[InboundMessage, RoomLine]":
        self.count += 1
        mid = f"in{self.count}"
        msg = InboundMessage(**{**dict(channel="whatsapp", sender=ROOM[2], conversation_id=ROOM[2],
                                       author=author, message_id=mid, text=text), **more})
        return msg, RoomLine(message_id=mid, author_id=author, author_label=PEOPLE.get(author, ""), text=text,
                             ts=self.clock())

    async def write(self, text, author="11", **more) -> None:
        """A line that only joins the room."""
        await self.buffer.append(self.tenant, "whatsapp", ROOM[2], self.message(text, author, **more)[1])

    async def bot_says(self, text, mid) -> None:
        """Something the bot sends outside these turns: a notice, or the answer to a call."""
        await self.buffer.append(self.tenant, "whatsapp", ROOM[2], RoomLine(
            message_id=f"bot:{mid}", author_id="", author_label="auxiliar", text=text, ts=self.clock(),
            from_bot=True, bot_ids=(f"bot:{mid}",)))

    async def hear(self, text, author="11", *, team=False, enabled=True, **more):
        msg, line = self.message(text, author, **more)
        return await self.unasked.hear(tenant_id=self.tenant, group=self.group, msg=msg, line=line,
                                       enabled=enabled, team=team)

    async def run(self, turn, session_id):
        self.ran.append((turn, session_id))
        if self.during is not None:
            await self.during()
        return self.reply

    async def say(self, text):
        self.said.append(text)
        return SendResult(ok=self.sends, message_ids=[f"out{len(self.said)}"])

    async def speak(self, text, author="11", *, enabled=True, line=None, **more):
        """One line, as a host plays it: it joins the room, and then it is offered."""
        msg, own = self.message(text, author, **more)
        line = own if line is None else line
        await self.buffer.append(self.tenant, "whatsapp", ROOM[2], line)
        return await self.unasked.speak(tenant_id=self.tenant, group=self.group, msg=msg, line=line,
                                        enabled=enabled, run=self.run, say=self.say)

    async def lively(self) -> None:
        """Three lines of two people, a moment ago."""
        for text, author in (("plantei couve no canteiro novo", "12"), ("a minha já deu folha grande", "13"),
                             ("com essa chuva cresce rápido", "12")):
            self.clock.now += 10
            await self.write(text, author)
        self.clock.now += 10

    def marks(self) -> "dict[str, object]":
        return {k: self.redis.data[k] for k in self.redis.keys()}
