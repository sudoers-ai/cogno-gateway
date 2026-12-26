"""Doubles for the ``rooms.live`` tests: the limits, the reader and the keys they share, and the Redis of
``rooms_fakes`` with the commands the marks need. No network."""

from __future__ import annotations

from cogno_gateway.rooms.keys import RoomKeys
from cogno_gateway.rooms.live.brakes import LiveFamilies
from cogno_gateway.rooms.live.limits import LiveLimits
from cogno_gateway.rooms.live.portuguese import PORTUGUESE
from cogno_gateway.rooms.live.reader import LineReader
from tests.unit.rooms_fakes import FakeRedis, digits_only, fold

LIVE = LiveLimits(daily_cap=4, hourly_cap=2, interval_s=900, min_chars=8, window_s=400, lively_lines=3,
                  lively_people=2, open_question_from_s=120, open_question_until_s=2400, spoke_s=2000,
                  team_quiet_s=200, hush_s=50_000, sad_s=1500, turn_limit_s=30.0, cancel_grace_s=4.0,
                  clock_skew_s=5.0)
FAMILIES = LiveFamilies.under("room")
READER = LineReader(PORTUGUESE, fold=fold, bot_words=("Zumbi",))
ROOM = ("club", "whatsapp", "room-777")


def live(**changed) -> LiveLimits:
    return LiveLimits(**{**{f: getattr(LIVE, f) for f in LIVE.__dataclass_fields__}, **changed})


def live_keys(families: LiveFamilies = FAMILIES) -> RoomKeys:
    return RoomKeys(room_prefix="room", private_prefix="dm", families=families.table(),
                    canonical_person=digits_only)


class LiveRedis(FakeRedis):
    """And ``GET``, ``INCR`` and ``SET … GET``."""

    async def set(self, key, value, nx=False, ex=None, get=False):
        before = self._out(self._live(key))
        done = await super().set(key, value, nx=nx, ex=ex)
        return before if get else done

    async def get(self, key):
        self._said("get", key)
        return self._out(self._live(key))

    async def incr(self, key):
        self._said("incr", key)
        self.data[key] = int(self._live(key) or 0) + 1
        return self.data[key]
