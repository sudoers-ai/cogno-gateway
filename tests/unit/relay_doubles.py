"""Doubles the tests of ``cogno_gateway.relay`` share: a Redis in memory, a channel, a registry."""

import asyncio
from types import SimpleNamespace

from cogno_gateway.types import SendResult


class StoreDown(Exception):
    pass


class FakeRedis:
    """The calls the ledger makes. A script is known by the mark in its first line and does here, in one
    step, what it says it does. ``down`` makes every call fail. Time is ``now``, moved by the test."""

    def __init__(self):
        self.now, self.down = 1000.0, False
        self.values, self.ends, self.calls = {}, {}, []

    def _ask(self, *call):
        if self.down:
            raise StoreDown("redis://user:pass@example.com")
        self.calls.append(call)
        for key in [k for k, end in self.ends.items() if end <= self.now]:
            self.values.pop(key, None)
            self.ends.pop(key)

    async def exists(self, key):
        self._ask("exists", key)
        return int(key in self.values)

    async def delete(self, key):
        self._ask("delete", key)
        self.values.pop(key, None)

    async def zrem(self, key, member):
        self._ask("zrem", key)
        self.values.get(key, {}).pop(member, None)

    async def zrangebyscore(self, key, low, high):
        self._ask("zrangebyscore", key)
        found = sorted(self.values.get(key, {}).items(), key=lambda pair: (pair[1], pair[0]))
        return [m.encode() for m, score in found if float(low) <= score <= float(high)]

    async def eval(self, script, count, *args):
        await asyncio.sleep(0)                      # two callers may meet here, never inside a script
        mark = script.strip().splitlines()[0].rsplit(":", 1)[1]
        self._ask(mark, *args[:count])
        return getattr(self, "_" + mark.lower())(args[:count], args[count:])

    def _mark(self, keys, args):
        self.values[keys[0]] = int(self.values.get(keys[0], 0)) + 1
        self.ends[keys[0]] = self.now + int(args[0])
        return 1

    def _end(self, keys, args):
        for key, lasts in [(keys[1], int(args[1])), *((key, int(args[2])) for key in keys[2:])]:
            if lasts > 0:
                self.values[key], self.ends[key] = "1", self.now + lasts
        if args[0] == "1" and keys[0] in self.values:
            self.values[keys[0]] = int(self.values[keys[0]]) - 1
            if self.values[keys[0]] <= 0:
                del self.values[keys[0]]
        return 1

    def _whose(self, keys, args):
        sending = int(self.values.get(keys[1], 0)) > 0 or keys[2] in self.values
        return [int(keys[0] in self.values), int(sending)]

    def _record(self, keys, args):
        pause, lines = keys
        if self.ends.get(pause, 0) - self.now < int(args[1]):
            self.values[pause], self.ends[pause] = args[0], self.now + int(args[1])
        kept = self.values.setdefault(lines, {})
        added = int(args[3] not in kept)
        kept[args[3]] = float(args[2])
        for old in [m for m, score in kept.items() if score <= float(args[4])]:
            del kept[old]
        for old, _ in sorted(kept.items(), key=lambda p: (p[1], p[0]))[:max(0, len(kept) + int(args[5]) + 1)]:
            del kept[old]
        self.ends[lines] = self.now + int(args[6])
        return added

    def _hold(self, keys, args):
        pause, held, due = keys
        if pause not in self.values:
            return 0
        kept = self.values.setdefault(held, [])
        kept.append(args[0])
        del kept[:-int(args[4])]
        self.values.setdefault(due, {})[args[1]] = float(args[2])
        self.ends[held] = self.ends[due] = self.now + int(args[3])
        return 1

    def _claim(self, keys, args):
        pause, held, due = keys
        if args[2] == "0" and pause in self.values:
            self.values.setdefault(due, {})[args[0]] = float(args[1])
            return []
        self.values.get(due, {}).pop(args[0], None)
        return [line.encode() for line in self.values.pop(held, [])]


class FakeChannel:
    """A channel that keeps what it was given and answers the next of ``answers``, the last one for
    good. An exception among them is raised."""

    def __init__(self, name="telegram", *answers):
        self.name, self.sent = name, []
        self.answers = list(answers) or [SendResult(ok=True, message_ids=["id-1"])]

    async def send(self, recipient, message):
        self.sent.append((recipient, message))
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        await asyncio.sleep(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


def registered(channel, tenant="acme", provider=""):
    return SimpleNamespace(tenant_id=tenant, channel=channel, provider=provider or channel.name)


class FakeRegistry:
    def __init__(self, *found, keys=None, first=None):
        self.found, self.keys, self.first = list(found), keys or {}, first

    def get(self, key):
        return self.keys.get(key)

    def for_provider(self, tenant_id, provider):
        return next((r for r in self.found if r.provider == provider), None)

    def for_tenant(self, tenant_id):
        return self.first
