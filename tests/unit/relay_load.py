"""Two companies at once, in a time that is only counted: who wrote what to whom, and where it ended up.

Everything that waits (the store, a send, the text of a recording) gives way a number of times taken from one
seed, so a run is the same every time and two runs with different seeds meet in different places. The people
of both companies have the SAME ids. What each attendant writes is meant for the contact their own phone last
told them about, and that is what a delivery is compared with.
"""

import asyncio
import random
from collections import Counter

import httpx

from cogno_gateway.relay import handoff as H
from cogno_gateway.relay.wording import Wording

COMPANIES, ATTENDANTS = ("acme", "globex"), ("a1", "a2")
CONTACTS = tuple(f"c{n}" for n in range(5))
_LEFT = (H.EXPIRED, H.UNREACHABLE)
IDLE_S = 60


def _text(key, lang, **fields):
    return "|".join([key, *(str(v) for v in fields.values())])


class Load:
    """One run. ``failing`` is how often a send is refused, and how often its answer is lost: of those, every
    other one never arrived."""

    def __init__(self, seed, *, rounds=40, failing=0.04):
        self.chance, self.rounds, self.failing = random.Random(seed), rounds, failing
        self.now, self.calls, self.serial = 1000.0, 0, 0
        self.told = {}                                  # (company, attendant) -> the contact they are with
        self.begun = Counter()                          # and how many conversations with them were not ended
        self.meant, self.written, self.outcomes = {}, {}, {}
        self.tried, self.arrived, self.notices = Counter(), Counter(), Counter()    # tried: it may have arrived
        self.flying = 0
        self.telling, self.teller = set(), {}           # the rows whose attendant is being told, and by which task
        self.heard = set()                              # the rows whose notice an attendant has read
        self.last = {}                                  # task -> the last step it took
        self.marked, self.overtaken = {}, {}            # task -> the row it marked, before and after its ending
        self.wrong, self.crossed, self.ended_wrong, self.after_end, self.after_window = [], [], [], [], []
        self.cut_short = []                             # ended by silence, and somebody had just written
        self.tasks = []
        load = self

        class Store(H.InMemoryHandoffStore):
            """Every call takes a while to get there and a while to come back; the step itself is one."""

        def slow(name):
            step = getattr(H.InMemoryHandoffStore, name)

            async def call(store, *args, **more):
                await load.wait(3)
                load.calls += 1
                found = await step(store, *args, **more)
                if name in ("open", "promote", "call") and found and getattr(found, "status", H.ACTIVE) == H.ACTIVE:
                    row_id = found.id if name == "open" else args[1]
                    load.telling.add(row_id)
                    load.teller[asyncio.current_task()] = row_id
                    load.notices["row called"] += name != "open"
                if name == "mark_announced" or name == "finish" and found:
                    load.telling.discard(args[1])
                if name == "touch" and found is not None and "was" not in more:
                    load.marked[asyncio.current_task()] = args[1]
                if name == "finish" and found:
                    row = store._by_id[args[1]]
                    given_up = row.status == H.UNREACHABLE and load.last.get(asyncio.current_task()) == "call"
                    load.notices["row given up" if given_up else f"row {row.status}"] += 1
                    if row.status == H.EXPIRED_IDLE and load.now - row.last_activity_at <= IDLE_S:
                        load.cut_short.append(row.id)
                    load.overtaken.update({t: i for t, i in load.marked.items() if i == args[1]})
                load.last[asyncio.current_task()] = name
                await load.wait(3)
                return found
            return call
        for name in [n for n, v in vars(H.InMemoryHandoffStore).items()
                     if not n.startswith("_") and asyncio.iscoroutinefunction(v)]:
            setattr(Store, name, slow(name))
        self.store = Store(clock=self.tick)
        self.relay = H.HumanRelay(
            self.store, wording=Wording(_text), clock=self.tick,
            roles=H.HandoffRoles(frozenset({"CLIENT"}), frozenset({"STAFF"})),
            times=H.HandoffTimes(reminder_default=2, reminder_max=30, idle_default=5, idle_min=1, idle_max=90))

    def tick(self):
        self.now += 0.001
        return self.now

    async def wait(self, top):
        for _ in range(self.chance.randrange(top)):
            await asyncio.sleep(0)

    # ── the channel of one company, and the phones it reaches ────────────────────────────────────
    def sender(self, tenant):
        async def send(to, text):
            kind, taken = self.chance.random(), False
            self.calls += 1
            self.flying += 1
            self.tried[tenant, text.rsplit("|", 1)[-1]] += kind >= self.failing
            self.notices[text.split("|")[0]] += 1
            try:
                await self.wait(6)
                if kind < self.failing:
                    raise httpx.ConnectError("refused")
                if kind >= self.failing * 1.5:
                    self.receive(tenant, to, text)
                await self.wait(4)
                if kind < self.failing * 2:
                    raise httpx.ReadTimeout("lost")
                taken = True
                return H.DeliveryState.SENT
            finally:
                self.flying -= 1
                self.last[asyncio.current_task()] = "send"
                if not taken and text.split("|")[0] in ("opening", "promoted"):
                    self.telling.discard(self.teller.get(asyncio.current_task()))
        return send

    async def send_for(self, tenant):
        await self.wait(3)
        return self.sender(tenant)

    def receive(self, tenant, to, text):
        key, _, rest = text.partition("|")
        if key in ("opening", "promoted"):
            said_before = {row.id for row in self.store._where(tenant, H.ACTIVE, client_id=rest, agent_id=to)}
            if not said_before & self.heard:            # a notice said again is about the same conversation
                self.begun[tenant, to] = 1 + self.begun[tenant, to] * (self.told.get((tenant, to)) == rest)
            self.heard |= said_before
            self.told[tenant, to] = rest
        elif key in ("finished_agent", "idle_agent") and self.told.get((tenant, to)) == rest:
            # A contact who asks again at once: the new notice may get there before the old goodbye.
            self.begun[tenant, to] -= 1
            if not self.begun[tenant, to]:
                self.told[tenant, to] = None
        said = text.rsplit("|", 1)[-1]
        if said not in self.meant:
            return
        company, author, reader = self.meant[said]
        self.arrived[said] += 1
        if company != tenant:
            self.crossed.append((said, tenant, to))
        if author in ATTENDANTS:                        # raw, to a contact
            if to != reader:
                self.wrong.append((said, reader, to))
            if not self.store._where(tenant, H.ACTIVE, client_id=to, agent_id=author):
                (self.after_window if asyncio.current_task() in self.overtaken else self.after_end).append(said)
        elif key != "client_line" or rest.split("|")[0] != author:
            self.wrong.append((said, author, rest))

    # ── the people ───────────────────────────────────────────────────────────────────────────────
    async def write(self, tenant, author, text, reader, delay, arrived):
        """A message that ARRIVED at ``arrived``; its text is ready ``delay`` turns of the loop later."""

        async def ended(row):
            if row.client_id != reader:
                self.ended_wrong.append((tenant, author, reader, row.client_id))
        await self.wait(delay)
        self.calls += 1
        outcome = await self.relay.relay(tenant_id=tenant, sender_id=author, text=text, received_at=arrived,
                                         send=self.sender(tenant), on_finish=ended)
        self.marked.pop(asyncio.current_task(), None)
        self.overtaken.pop(asyncio.current_task(), None)
        if text in self.meant:
            self.outcomes[text] = outcome
        return outcome

    def compose(self, tenant, author, reader):
        self.serial += 1
        said = f"{tenant}-{author}-{self.serial}"
        self.meant[said] = (tenant, author, reader)
        return said

    async def attend(self, tenant, author):
        for _ in range(self.rounds):
            await self.wait(60)
            reader, arrived = self.told.get((tenant, author)), self.tick()  # written and there, in one instant
            ends = self.chance.random() < 0.3
            text = "finish" if ends else self.compose(tenant, author, reader)
            for _ in range(2 if ends and self.chance.random() < 0.2 else 1):       # typed twice, now and then
                self.tasks.append(asyncio.ensure_future(
                    self.write(tenant, author, text, reader, self.chance.choice((1, 4, 90)), arrived)))

    async def ask(self, tenant, author):
        for _ in range(self.rounds):
            await self.wait(40)
            outcome = await self.write(tenant, author, self.compose(tenant, author, None), None,
                                       self.chance.choice((1, 4, 40)), self.tick())
            if not outcome and self.chance.random() < 0.6:
                self.calls += 1
                await self.relay.start(tenant_id=tenant, client_id=author, client_label=author, enabled=True,
                                       agent_id=self.chance.choice(ATTENDANTS), client_role="CLIENT",
                                       reason="asked", send=self.sender(tenant))

    async def sweep(self):
        for _ in range(self.rounds):
            await self.wait(120)
            jump = self.chance.choice((0, 0, 20, 61))
            while jump and (self.flying or self.telling):
                await asyncio.sleep(0)                  # nothing takes a minute to be sent
            self.now += jump
            await self.relay.remind(send_for=self.send_for, remind_after_s=30)
            await self.relay.expire(queue_ttl_s=900, idle_ttl_s=IDLE_S, send_for=self.send_for)

    async def run(self):
        people = [self.attend(t, a) for t in COMPANIES for a in ATTENDANTS]
        people += [self.ask(t, c) for t in COMPANIES for c in CONTACTS]
        await asyncio.gather(*people, self.sweep(), self.sweep())
        await asyncio.gather(*self.tasks)
        self.failing = 0
        for _ in range(200):                                                # everybody goes home
            left = [row for t in COMPANIES for row in await self.store.open_for_tenant(t)]
            if not left:
                return self
            for row in left:
                if row.status == H.ACTIVE:
                    await self.relay.finish(row, send=self.sender(row.tenant_id))
            await self.relay.expire(queue_ttl_s=None, idle_ttl_s=None, send_for=self.send_for)
        raise AssertionError("somebody is still in line")

    # ── what became of each message ──────────────────────────────────────────────────────────────
    def repeated(self):
        """Handed to a channel again, when it may have arrived already."""
        return [said for said in self.meant if self.tried[self.meant[said][0], said] > 1]

    def lost(self):
        """Never taken by a channel, and nobody was told: not whoever wrote it, not the agent, not the log."""
        kept = {m: self.store._by_id[i].status for i, said in self.store._messages.items() for _, m in said}
        return [said for said, outcome in self.outcomes.items()
                if not self.tried[self.meant[said][0], said] and outcome
                and outcome.delivery is not H.DeliveryState.NOT_SENT
                and outcome.kind not in ("repeat", "mistyped", "queued") and kept.get(said) not in _LEFT]

    def not_carried(self):
        """Written while waiting, and never taken by the channel of an attendant who WAS told of the contact."""
        return [m for i, said in self.store._messages.items() for _, m in said
                if self.store._by_id[i].announced_at is not None and m in self.outcomes
                and self.outcomes[m].kind == "queued" and not self.tried[self.meant[m][0], m]]
