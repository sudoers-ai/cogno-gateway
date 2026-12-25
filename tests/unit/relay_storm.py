"""Two processes over one store, in a time that is only counted: what each phone shows, and when.

Everything takes a while: a call of the store, a send (0.05 to 1.6 seconds, and more when its answer is lost),
the text of a recording. Every second and every choice comes from one seed, so a run is the same every time.
The channel refuses a message, answers that it did not take it, loses the answer of one it delivered, and loses
one it never delivered. A process dies between two calls of the store, with everything it was doing, and comes
back. The clock of the hosts is moved forward now and then.

Each conversation has a label of its own, so a phone says which one its reader believes to be in. What an
attendant writes is meant for that contact, and is compared with who got it.
"""

import asyncio
import random
import selectors
from collections import Counter, defaultdict

import httpx

from cogno_gateway.relay import handoff as H
from cogno_gateway.relay.wording import Wording
from cogno_gateway.types import SendResult

COMPANIES, ATTENDANTS = ("acme", "globex"), ("a1", "a2")
CONTACTS = tuple(f"c{n}" for n in range(6))
NOTICES, ENDINGS = ("opening", "promoted"), ("finished_agent", "idle_agent")
TURNS = ("opening_client", "promoted_client")


class _NoWait(selectors.SelectSelector):
    """Instead of waiting, the time moves."""

    now = 0.0

    def select(self, timeout=None):
        if timeout is None:
            raise RuntimeError("everybody waits for somebody")
        self.now += max(timeout, 0)
        return super().select(0)


class CountedTime(asyncio.SelectorEventLoop):
    def __init__(self):
        self._counted = _NoWait()
        super().__init__(self._counted)

    def time(self):
        return self._counted.now


def _text(key, lang, **fields):
    return "|".join([key, *(str(v) for v in fields.values())])


class Conversation:
    """One row, as it was: ``begun`` when its attendant could be told, ``ended`` when it was closed."""

    def __init__(self, row):
        self.row, self.begun, self.ended = row, None, None


class Storm:
    """One run of ``seconds``. ``refused`` and ``lost`` are how often a send ends so (half of the lost ones
    never arrived), ``dies`` how often a call of the store is the last of its process, ``steps`` whether the
    clock is moved. ``on_the_way`` is how long a message of an attendant takes to arrive at most, and
    ``margin`` what the host takes off the moment it arrived."""

    def __init__(self, seed, *, seconds=900, refused=0.04, lost=0.04, dies=0.0, steps=False, on_the_way=0.0,
                 margin=0.0):
        self.chance, self.seconds, self.refused, self.lost = random.Random(seed), seconds, refused, lost
        self.dies, self.steps, self.on_the_way, self.margin = dies, steps, on_the_way, margin
        self.loop, self.ahead = CountedTime(), 0.0
        self.count, self.window = Counter(), 0.0
        self.meant, self.outcomes, self.read, self.fate = {}, {}, Counter(), defaultdict(list)
        self.phone = defaultdict(list)                  # (company, attendant) -> the labels begun and not ended
        self.rows, self.labels, self.serial = {}, {}, 0
        self.marked = {}                                # task -> the row it marked last, and when
        self.carrier = {}                               # row -> the task that got what was kept for it
        self.host_of, self.dead, self.doing = {}, set(), ({}, {})
        storm = self

        class Store(H.InMemoryHandoffStore):
            pass

        def slow(name):
            step = getattr(H.InMemoryHandoffStore, name)

            async def call(store, *args, **more):
                await storm.passes(name)
                found = await step(store, *args, **more)
                storm.saw(name, args, more, found)
                await storm.passes(name)
                return found
            return call
        for name in [n for n, v in vars(H.InMemoryHandoffStore).items()
                     if not n.startswith("_") and asyncio.iscoroutinefunction(v)]:
            setattr(Store, name, slow(name))
        self.store = Store(clock=self.wall)
        self.relays = [H.HumanRelay(
            self.store, wording=Wording(_text), clock=self.wall,
            roles=H.HandoffRoles(frozenset({"CLIENT"}), frozenset({"STAFF"})),
            times=H.HandoffTimes(reminder_default=1, reminder_max=30, idle_default=2, idle_min=1, idle_max=90))
            for _ in self.doing]

    def wall(self):
        return 1.0e9 + self.loop.time() + self.ahead

    # ── the store ────────────────────────────────────────────────────────────────────────────────
    async def passes(self, name):
        """On the way to the store or back, where a process may die."""
        me = asyncio.current_task()
        host = self.host_of.get(me)
        if host is not None and me not in self.dead and self.chance.random() < self.dies:
            self.count["deaths"] += 1
            self.dead.update(self.doing[host])
            for task in [t for t in self.doing[host] if t is not me]:
                task.cancel()
        self.alive()
        await asyncio.sleep(self.chance.uniform(0.001, 0.02))
        self.count["calls"] += 1

    def alive(self):
        if asyncio.current_task() in self.dead:         # nothing it still wanted to do happens
            raise asyncio.CancelledError

    def saw(self, name, args, more, found):
        now = self.loop.time()
        if name == "open" and isinstance(found, H.Handoff):
            self.rows[found.id] = self.labels[found.client_label] = Conversation(found)
            if found.status == H.ACTIVE:
                self.rows[found.id].begun = now
        elif name == "promote" and found not in (None, False):
            self.rows[args[1]].begun = now
        elif name == "finish" and found:
            self.rows[args[1]].ended = now
        elif name == "mark_announced" and found is not None:
            self.carrier[args[1]] = asyncio.current_task()
        elif name == "touch" and found is not None and "was" not in more:
            self.marked[asyncio.current_task()] = (args[1], now)

    def between(self, tenant, contact, attendant):
        return [c for c in self.rows.values() if c.begun is not None and (
            c.row.tenant_id, c.row.client_id, c.row.agent_id) == (tenant, contact, attendant)]

    # ── the channel, and the phones ──────────────────────────────────────────────────────────────
    def sender(self, tenant):
        async def send(to, text):
            self.alive()
            self.count["sends"] += 1
            began, mark = self.loop.time(), self.marked.get(asyncio.current_task())
            how, takes, half = self.chance.random(), self.chance.uniform(0.05, 1.6), self.chance.random()
            fate = self.fate[text.rsplit("|", 1)[-1]]
            await asyncio.sleep(takes * half)
            if how < self.refused:
                fate.append("refused")
                if how < self.refused / 2:
                    raise httpx.ConnectError("refused")
                return SendResult(ok=False, error="502 bad gateway")
            if how >= self.refused + self.lost / 2:
                self.arrives(tenant, to, text, began, mark)
            if how < self.refused + self.lost:
                fate.append("lost")
                await asyncio.sleep(self.chance.uniform(2, 8))
                raise httpx.ReadTimeout("lost")
            await asyncio.sleep(takes * (1 - half))
            return SendResult(ok=True, message_ids=["id"])
        return send

    async def send_for(self, tenant):
        await asyncio.sleep(0.01)
        return self.sender(tenant)

    def arrives(self, tenant, to, text, began, mark):
        key, _, rest = text.partition("|")
        now, shown = self.loop.time(), self.phone[tenant, to]
        if key in NOTICES and rest not in shown:
            shown.append(rest)
        elif key in ENDINGS and rest in shown:
            shown.remove(rest)
        elif key == "reminder" and not self.lasted(self.labels[rest], began):
            self.count["reminders of somebody who left"] += 1
        elif key in TURNS and not any(self.lasted(c, began) for c in self.rows.values()
                                      if (c.row.tenant_id, c.row.client_id) == (tenant, to)):
            self.count["turns in no conversation"] += 1
        said = text.rsplit("|", 1)[-1]
        if said in self.meant:
            self.reaches(said, tenant, to, key, rest.split("|")[0], now, mark)

    @staticmethod
    def lasted(conversation, moment):
        return conversation.begun is not None and conversation.begun <= moment and (
            conversation.ended is None or moment < conversation.ended)

    def reaches(self, said, tenant, to, key, label, now, mark):
        """The six counts, but for what never arrives."""
        company, author, reader = self.meant[said]
        self.read[said] += 1
        if company != tenant:
            self.count["c: in another company"] += 1
            return
        by_attendant = author in ATTENDANTS
        with_them = self.between(tenant, to, author) if by_attendant else self.between(tenant, author, to)
        if by_attendant and to != reader:
            self.count["a: to a contact it was not written for"] += 1
        elif not by_attendant and (key != "client_line" or self.labels[label].row.client_id != author
                                   or not with_them):
            self.count["b: to an attendant who is not theirs"] += 1
        elif not any(self.lasted(c, now) for c in with_them):
            ended = max(c.ended for c in with_them if c.ended is not None)
            on_its_way = mark is not None and mark[1] <= ended == self.rows[mark[0]].ended
            self.count["f: after the end, " + ("on its way" if on_its_way else "BEYOND")] += 1
            if on_its_way:
                self.window = max(self.window, now - ended)

    # ── the people ───────────────────────────────────────────────────────────────────────────────
    def compose(self, tenant, author, reader):
        self.serial += 1
        said = f"{tenant}#{author}#{self.serial}"
        self.meant[said] = (tenant, author, reader)
        return said

    def run_on(self, host, work):
        task = self.loop.create_task(work)
        self.host_of[task] = host
        self.doing[host][task] = True
        task.add_done_callback(self.doing[host].pop)

    async def message(self, host, tenant, author, text, reader, arrived, ready):
        """One message, whose text is ready some time after it arrived."""
        async def ended(row):
            self.count["a: ended with somebody it was not written for"] += row.client_id != reader
        await asyncio.sleep(ready)
        send = self.sender(tenant)
        outcome = await self.relays[host].relay(tenant_id=tenant, sender_id=author, text=text, send=send,
                                                received_at=arrived, on_finish=ended)
        self.marked.pop(asyncio.current_task(), None)
        self.outcomes[text] = outcome
        self.count[f"outcome {outcome.kind}"] += 1
        if not outcome and author in CONTACTS and self.chance.random() < 0.55:
            self.serial += 1
            await self.relays[host].start(
                tenant_id=tenant, client_id=author, agent_id=self.chance.choice(ATTENDANTS), send=send,
                client_label=f"{author}~{self.serial}", client_role="CLIENT", enabled=True, reason="asked")

    def ready(self):
        """A text is there at once; a recording takes a while."""
        return self.chance.uniform(1, 25) if self.chance.random() < 0.35 else self.chance.uniform(0, 0.06)

    async def attend(self, tenant, author):
        while self.loop.time() < self.seconds:
            await asyncio.sleep(self.chance.expovariate(1 / 9))
            shown = self.phone[tenant, author]
            reader = self.labels[shown[-1]].row.client_id if shown else None
            text = "finish" if self.chance.random() < 0.25 else self.compose(tenant, author, reader)
            takes = self.chance.uniform(0, self.on_the_way)
            for _ in range(2 if text == "finish" and self.chance.random() < 0.2 else 1):      # typed twice
                self.run_on(self.chance.randrange(2), self.message_later(tenant, author, text, reader, takes))

    async def message_later(self, tenant, author, text, reader, takes):
        await asyncio.sleep(takes)
        await self.message(self.host_of[asyncio.current_task()], tenant, author, text, reader,
                           self.wall() - self.margin, self.ready())

    async def ask(self, tenant, author):
        while self.loop.time() < self.seconds:
            await asyncio.sleep(self.chance.expovariate(1 / 11))
            host = self.chance.randrange(2)
            self.run_on(host, self.message(host, tenant, author, self.compose(tenant, author, None), None,
                                           self.wall(), self.ready()))

    async def sweep(self, host, until):
        """The timer of one process. It starts again with it."""
        async def times_for(tenant):
            return (1, 1) if tenant == "acme" else (1, 2)

        async def one_pass():
            await self.relays[host].remind(send_for=self.send_for, remind_after_s=20)
            await self.relays[host].expire(queue_ttl_s=240, idle_ttl_s=60, send_for=self.send_for,
                                           times_for=times_for)
        while self.loop.time() < until:
            await asyncio.sleep(self.chance.uniform(8, 20))
            self.run_on(host, one_pass())

    async def ends_from_outside(self):
        """A button of a panel, or a contact who gave up: the host ends it, whoever wrote last."""
        while self.loop.time() < self.seconds:
            await asyncio.sleep(self.chance.expovariate(1 / 60))
            tenant = self.chance.choice(COMPANIES)
            rows = [h for h in self.store._by_id.values() if (h.tenant_id, h.status) == (tenant, H.ACTIVE)]
            if rows:
                host = self.chance.randrange(2)
                self.run_on(host, self.relays[host].finish(self.chance.choice(rows), send=self.sender(tenant)))

    async def steps_of_the_clock(self):
        while self.steps and self.loop.time() < self.seconds:
            await asyncio.sleep(self.chance.expovariate(1 / 150))
            self.ahead += self.chance.choice((0.5, 5, 70))

    async def _run(self):
        quiet = self.seconds + 1200                     # nobody writes any more, and the timers go on
        await asyncio.gather(
            *[self.attend(t, a) for t in COMPANIES for a in ATTENDANTS],
            *[self.ask(t, c) for t in COMPANIES for c in CONTACTS],
            self.sweep(0, quiet), self.sweep(1, quiet), self.ends_from_outside(), self.steps_of_the_clock())
        while self.doing[0] or self.doing[1]:
            await asyncio.sleep(1)
        self.never_arrived()
        return self

    def run(self):
        try:
            return self.loop.run_until_complete(self._run())
        finally:
            self.loop.close()

    # ── what never arrived ───────────────────────────────────────────────────────────────────────
    def never_arrived(self):
        self.count["e: twice"] = sum(n > 1 for n in self.read.values())
        rows = {m: self.store._by_id[i] for i, said in self.store._messages.items() for _, m in said}
        for said, outcome in self.outcomes.items():
            if said not in self.meant or self.read[said] or not outcome or (
                    outcome.delivery is H.DeliveryState.NOT_SENT or outcome.kind in ("repeat", "mistyped")):
                continue                                # it arrived, or whoever wrote it is told that it did not
            if outcome.kind != "queued":
                why = "its answer was lost" if self.fate[said][-1:] == ["lost"] else "UNKNOWN WHY"
            elif rows[said].status in (H.EXPIRED, H.UNREACHABLE):
                continue                                # they were told that nobody could attend them
            elif self.fate[said]:
                why = {"refused": "the channel refused it", "lost": "its answer was lost"}[self.fate[said][-1]]
            elif rows[said].id not in self.carrier:
                why = "it was ended from outside while it waited"
            else:
                why = ("its process died" if self.carrier[rows[said].id] in self.dead
                       else "its conversation ended first")
            self.count["d: " + why] += 1
        self.count["still waiting"] = sum(h.status in (H.ACTIVE, H.QUEUED) for h in self.store._by_id.values())
