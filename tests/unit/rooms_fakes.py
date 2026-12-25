"""Doubles for the ``rooms`` tests: a Redis in memory that keeps the rules the buffer leans on (glob
patterns with escapes, TTLs by the clock, ``SET NX``, sorted sets, a ``SCAN`` that may repeat a key), the
limits and keys the tests share, and a reader of names. No network."""

from __future__ import annotations

import json
import re
import unicodedata

from cogno_gateway.rooms.buffer import RoomLimits, RoomLine
from cogno_gateway.rooms.keys import PERSON, ROOM, TENANT, KeyFamily, RoomKeys

LIMITS = RoomLimits(lines=5, lines_ttl_s=600, line_chars=40, bot_ids=4, bot_ids_ttl_s=9000,
                    offtopic_hits=3, offtopic_window_s=120, mute_ttl_s=900, slot_chars=64)


def limits(**changed) -> RoomLimits:
    return RoomLimits(**{**{f: getattr(LIMITS, f) for f in LIMITS.__dataclass_fields__}, **changed})


def digits_only(user_id: str) -> str:
    """The host's canonical spelling, for the tests: a number is its digits."""
    digits = re.sub(r"\D", "", user_id)
    return digits or user_id


#: What a host might write beside the buffer: a mark per room, a note per contact under the canonical
#: spelling, and an index that only the tenant's purge can find.
FOREIGN = (KeyFamily("room_brake", ROOM), KeyFamily("dm_note", PERSON, canonical_person=True),
           KeyFamily("due_index", TENANT))


def room_keys(**changed) -> RoomKeys:
    return RoomKeys(**{**dict(room_prefix="room", private_prefix="dm", families=FOREIGN,
                              slots=("riddle",), canonical_person=digits_only), **changed})


def member(message_id: str, author: str, text: str = "hello", ts: float = 1.0, **more) -> RoomLine:
    return RoomLine(message_id=message_id, author_id=author, author_label="Somebody", text=text, ts=ts,
                    **more)


def bot(*provider_ids: str, answered: str = "", text: str = "answer", ts: float = 1.0) -> RoomLine:
    ids = tuple(f"bot:{i}" for i in provider_ids)
    return RoomLine(message_id=ids[0], author_id="", author_label="helper", text=text, ts=ts,
                    from_bot=True, answered=answered, bot_ids=ids)


class Clock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def glob(pattern: str) -> "re.Pattern[str]":
    """A Redis glob as a regular expression: ``* ? [set]`` and a backslash that makes the next one plain."""
    out, i = "", 0
    while i < len(pattern):
        c = pattern[i]
        if c == "\\" and i + 1 < len(pattern):
            i += 1
            out += re.escape(pattern[i])
        elif c == "*":
            out += ".*"
        elif c == "?":
            out += "."
        elif c == "[" and "]" in pattern[i:]:
            end = pattern.index("]", i)
            out += "[" + re.escape(pattern[i + 1:end]) + "]"
            i = end
        else:
            out += re.escape(c)
        i += 1
    return re.compile(out, re.S)


class FakePipeline:
    """A ``MULTI``: the commands wait, and the server applies all of them or none. ``execute`` is the only
    moment anything is sent, so the connection may break before a command, before the ``EXEC`` (nothing was
    applied) or after it (everything was, and nobody heard)."""

    def __init__(self, redis: "FakeRedis") -> None:
        self.redis, self.waiting = redis, []

    def __getattr__(self, name):
        def later(*args, **kwargs):
            self.waiting.append((name, args, kwargs))
            return self
        return later

    async def execute(self):
        for name, args, _kwargs in self.waiting:
            self.redis._said(name, args[0])
        self.redis._said("exec")
        self.redis.applying = True                    # from here on it is the server's, and it does not stop
        out = [await getattr(self.redis, name)(*args, **kwargs) for name, args, kwargs in self.waiting]
        self.redis.applying = False
        self.redis._said("exec's reply")
        return out


class FakeRedis:
    """The commands the buffer sends. ``fail`` makes every one raise, and ``breaks_after=n`` every one after
    the next ``n``: the connection, or the process, that is gone from there on. ``log`` keeps what was
    asked."""

    def __init__(self, clock: Clock, *, decode: bool = True) -> None:
        self.clock, self.decode, self.fail, self.breaks_after = clock, decode, False, None
        self.applying = False
        self.data: dict = {}
        self.ends: dict = {}
        self.log: list = []

    def _live(self, key):
        if key in self.ends and self.clock() >= self.ends[key]:
            self._gone(key)
        return self.data.get(key)

    def _gone(self, key) -> int:
        self.ends.pop(key, None)
        return 0 if self.data.pop(key, None) is None else 1

    def _said(self, name, *args) -> None:
        if self.applying:
            return
        self.log.append((name, *args))
        if self.breaks_after is not None:
            self.breaks_after -= 1
        if self.fail or (self.breaks_after is not None and self.breaks_after < 0):
            raise ConnectionError("redis://user:secret@db is down")

    def pipeline(self, transaction):
        assert transaction is True
        return FakePipeline(self)

    def _out(self, value):
        return value if self.decode or value is None else str(value).encode()

    def keys(self) -> "list[str]":
        return sorted(k for k in list(self.data) if self._live(k) is not None)

    def ttl(self, key) -> float:
        return self.ends[key] - self.clock() if self._live(key) is not None and key in self.ends else -1

    async def set(self, key, value, nx=False, ex=None):
        self._said("set", key)
        if nx and self._live(key) is not None:
            return None
        self.data[key] = value
        self.ends.pop(key, None)
        if ex is not None:
            self.ends[key] = self.clock() + ex
        return True

    async def getdel(self, key):
        self._said("getdel", key)
        value = self._live(key)
        self._gone(key)
        return self._out(value)

    async def exists(self, key):
        self._said("exists", key)
        return int(self._live(key) is not None)

    async def delete(self, key):
        self._said("delete", key)
        return self._gone(key)

    async def expire(self, key, seconds):
        self._said("expire", key)
        if self._live(key) is not None:
            self.ends[key] = self.clock() + seconds
        return int(key in self.data)

    async def rpush(self, key, *values):
        self._said("rpush", key)
        if self._live(key) is None:
            self.data[key] = []
        self.data[key].extend(values)

    async def ltrim(self, key, start, stop):
        self._said("ltrim", key)
        assert stop == -1
        self.data[key] = self.data[key][start:]

    async def lrange(self, key, start, stop):
        self._said("lrange", key)
        assert stop == -1
        return [self._out(v) for v in (self._live(key) or [])[start:]]

    async def llen(self, key):
        self._said("llen", key)
        return len(self._live(key) or [])

    def _zset(self, key) -> dict:
        return self._live(key) or {}

    def _ranked(self, key) -> list:
        return sorted(self._zset(key).items(), key=lambda kv: (kv[1], kv[0]))

    def _zdrop(self, key, members) -> int:
        mine = self._zset(key)
        gone = sum(mine.pop(m, None) is not None for m in list(members))
        if not mine:
            self._gone(key)
        return gone

    async def zadd(self, key, mapping):
        self._said("zadd", key)
        if self._live(key) is None:
            self.data[key] = {}
        self.data[key].update({m: float(s) for m, s in mapping.items()})

    async def zscore(self, key, name):
        self._said("zscore", key)
        return self._zset(key).get(name)

    async def zcard(self, key):
        self._said("zcard", key)
        return len(self._zset(key))

    async def zcount(self, key, low, high):
        self._said("zcount", key)
        assert low.startswith("(") and high == "+inf"
        return sum(s > float(low[1:]) for s in self._zset(key).values())

    async def zremrangebyscore(self, key, low, high):
        self._said("zremrangebyscore", key)
        assert low == "-inf"
        return self._zdrop(key, [m for m, s in self._ranked(key) if s <= high])

    async def zremrangebyrank(self, key, start, stop):
        self._said("zremrangebyrank", key)
        ranked = self._ranked(key)
        last = stop + len(ranked) if stop < 0 else stop
        return self._zdrop(key, [m for m, _s in ranked[start:last + 1]] if last >= start else [])

    async def scan_iter(self, match):
        self._said("scan", match)
        wanted = glob(match)
        found = [k for k in self.keys() if wanted.fullmatch(k)]
        for key in found + found[:1]:                 # SCAN may give a key twice
            yield self._out(key)

    async def eval(self, script, numkeys, *args):
        """What the purge script does, in Python. The integration test runs the script itself."""
        self._said("eval", *args[:numkeys])
        assert numkeys == 2 and "cjson.decode" in script and "PEXPIRE" in script
        lines, ids, who, room_ttl_ms = args
        items = self._live(lines) or []
        left = -1 if lines not in self.ends else int((self.ends[lines] - self.clock()) * 1000)
        keep, drop = [], []
        for raw in items:
            try:
                d = json.loads(raw)
            except ValueError:
                d = None
            if not isinstance(d, dict) or who not in (d.get("author_id"), d.get("answered")):
                keep.append(raw)
            elif d.get("from_bot") is True:
                drop += [d["message_id"], *d.get("bot_ids", [])]
        if len(keep) == len(items):
            return 0
        self._zdrop(ids, drop)
        self._gone(lines)
        left = room_ttl_ms if left < 0 else left
        if keep and left > 0:
            self.data[lines], self.ends[lines] = keep, self.clock() + left / 1000
        return len(items) - len(keep)


def fold(text: str) -> str:
    plain = "".join(c for c in unicodedata.normalize("NFKD", str(text)) if not unicodedata.combining(c))
    return " ".join(plain.casefold().split())


class Names:
    """A small :class:`~cogno_gateway.rooms.mentions.NameReader`: whole words, accents and case folded."""

    _WORD = re.compile(r"[^\s,.!?:;…()]+")

    def form(self, label):
        return " ".join(str(label or "").split())[:40]

    def words(self, text):
        return [fold(w) for w in self._WORD.findall(text)]

    def span(self, text, name):
        wanted = self.words(name)
        found = [(m.start(), m.end(), fold(m.group())) for m in self._WORD.finditer(text)]
        for i in range(len(found) - len(wanted) + 1):
            if wanted and [w for _a, _b, w in found[i:i + len(wanted)]] == wanted:
                return found[i][0], found[i + len(wanted) - 1][1]
        return None

    def written_in(self, text, names):
        there = [n for n in names if self.span(text, n)]
        return [n for n in there
                if not any(len(self.words(o)) > len(self.words(n)) and self.span(o, n) for o in there)]
