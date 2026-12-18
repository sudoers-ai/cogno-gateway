"""Pacing a long PRIVATE reply's chunks (``cogno_gateway.pacing``).

Two layers:

* the pure gap math and the :func:`send_paced` driver, with the clock injected (no real sleep);
* the wiring into ``TelegramChannel.send`` and ``EvolutionChannel.send`` — the "typing…" indicator
  shows BETWEEN chunks of a private reply when the host turned pacing on, never in a group, never
  when disabled, and never for a message that opted out with ``pace=False``.

No real network (``fake_httpx`` replaces ``httpx.AsyncClient``) and no real sleep (the module seam
``cogno_gateway.pacing._sleep`` is patched with a recorder): nothing is ever sent to a real number.
"""

import pytest

import cogno_gateway.pacing as pacing_mod
from cogno_gateway import ChannelConfig, EvolutionChannel, OutboundMessage, TelegramChannel
from cogno_gateway.pacing import ChunkPacing, gap_seconds, gaps_for, resolve, send_paced

# Synthetic recipients — never a real phone number.
TG = ChannelConfig(token="BOT123", secret="sek", max_chars=40)
EVO = ChannelConfig(base_url="http://evo:8080/", token="APIKEY", instance="inst1", max_chars=40)
PRIVATE_TG = "42"                       # a positive chat id is a 1:1 chat
GROUP_TG = "-100500"                    # a negative chat id is a group/supergroup
PRIVATE_WA = "5500000000@s.whatsapp.net"
GROUP_WA = "120000000000@g.us"

# Three paragraphs of 40 chars each → three chunks under max_chars=40.
THREE_CHUNK_TEXT = ("A" * 40) + "\n\n" + ("B" * 40) + "\n\n" + ("C" * 40)
ON = ChunkPacing(enabled=True)


@pytest.fixture
def recorded_sleep(monkeypatch):
    """Patch the module's sleep seam with an async recorder — the clock is injected, nothing waits."""
    slept: list[float] = []

    async def _fake(seconds):
        slept.append(seconds)

    monkeypatch.setattr(pacing_mod, "_sleep", _fake)
    return slept


# ── pure math ────────────────────────────────────────────────────────────────
def test_first_gap_is_zero_rest_within_band():
    gaps = gaps_for(["x", "y" * 40, "z" * 40], max_chars=40, pacing=ON)
    assert gaps[0] == 0.0
    assert all(ON.min_seconds <= g <= ON.max_seconds for g in gaps[1:])


def test_total_never_exceeds_budget():
    pac = ChunkPacing(enabled=True, min_seconds=3.0, max_seconds=3.0, total_budget_seconds=5.0)
    gaps = gaps_for(["c" * 40] * 6, max_chars=40, pacing=pac)
    assert sum(gaps) <= pac.total_budget_seconds + 1e-9
    assert gaps[1] == 3.0 and gaps[2] == 2.0 and gaps[3] == 0.0  # budget spent after two gaps


def test_gap_scales_and_clamps():
    assert gap_seconds(0, 40, ON) == ON.min_seconds          # short chunk → floor
    assert gap_seconds(40, 40, ON) == ON.max_seconds         # full chunk → ceiling
    assert gap_seconds(1000, 40, ON) == ON.max_seconds       # clamped above max_chars


def test_degenerate_band_returns_min():
    pac = ChunkPacing(enabled=True, min_seconds=2.0, max_seconds=1.0)
    assert gap_seconds(40, 40, pac) == 2.0                   # max <= min → floor


def test_resolve_requires_enabled_private_and_opt_in():
    assert resolve(ON, is_private=True, pace=True) is ON
    assert resolve(ON, is_private=False, pace=True) is None         # group
    assert resolve(ON, is_private=True, pace=False) is None         # opted out
    assert resolve(ChunkPacing(enabled=False), is_private=True, pace=True) is None


@pytest.mark.asyncio
async def test_send_paced_disabled_sends_back_to_back_no_clock(recorded_sleep):
    sent, typed = [], []

    async def _send(i, chunk):
        sent.append((i, chunk))

    async def _typing():
        typed.append(1)

    await send_paced(["a", "b", "c"], max_chars=40, pacing=None,
                     send_chunk=_send, show_typing=_typing)
    assert sent == [(0, "a"), (1, "b"), (2, "c")]
    assert typed == [] and recorded_sleep == []                     # no indicator, no sleep


@pytest.mark.asyncio
async def test_send_paced_order_typing_then_pause_then_chunk(recorded_sleep):
    log: list[str] = []

    async def _send(i, chunk):
        log.append(f"send{i}")

    async def _typing():
        log.append("typing")

    await send_paced(["a", "b" * 40, "c" * 40], max_chars=40, pacing=ON,
                     send_chunk=_send, show_typing=_typing)
    assert log == ["send0", "typing", "send1", "typing", "send2"]   # first leaves at once
    assert len(recorded_sleep) == 2                                 # one pause before each later chunk


@pytest.mark.asyncio
async def test_send_paced_swallows_typing_failure(recorded_sleep):
    sent: list[int] = []

    async def _send(i, chunk):
        sent.append(i)

    async def _boom():
        raise RuntimeError("typing down")

    await send_paced(["a", "b" * 40], max_chars=40, pacing=ON,
                     send_chunk=_send, show_typing=_boom)
    assert sent == [0, 1]                                           # send proceeds despite the failure


@pytest.mark.asyncio
async def test_send_paced_slow_indicator_never_stacks_onto_the_pause():
    """A slow indicator (0.4s real — Evolution's presence answers after seconds) must run IN
    PARALLEL with the pause, never on top of it. With a 0.05s band and a 0.1s budget the whole
    paced send stays well under the time the indicators would add if awaited in series, and every
    indicator task is cancelled when its pause ends, so none is left pending. REGRESSION: the
    first cut awaited ``show_typing()`` before sleeping, so each later chunk cost ~4s of indicator
    ON TOP of its pause and six parts blew past the 10s budget."""
    import asyncio
    import time

    started: list[int] = []
    finished: list[int] = []

    async def _slow_typing():
        started.append(1)
        await asyncio.sleep(0.4)
        finished.append(1)

    async def _send(i, chunk):
        pass

    pac = ChunkPacing(enabled=True, min_seconds=0.05, max_seconds=0.05, total_budget_seconds=0.1)
    t0 = time.monotonic()
    await send_paced(["x" * 40] * 6, max_chars=40, pacing=pac,
                     send_chunk=_send, show_typing=_slow_typing)
    elapsed = time.monotonic() - t0

    assert started                                   # the indicator was fired for each paced chunk
    assert finished == []                            # each was cancelled at its pause, none completed
    assert elapsed < 0.2                             # the 0.4s indicators never stacked onto the pauses
    leftover = [t for t in asyncio.all_tasks()
                if t is not asyncio.current_task() and not t.done()]
    assert leftover == []                            # no indicator task left pending


# ── channel wiring ────────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_telegram_private_paces_between_chunks(fake_httpx, recorded_sleep):
    cfg = ChannelConfig(token="BOT123", secret="sek", max_chars=40, chunk_pacing=ON)
    await TelegramChannel(cfg).send(PRIVATE_TG, OutboundMessage(text=THREE_CHUNK_TEXT))
    sends = [c for c in fake_httpx.calls if "sendMessage" in c["url"]]
    typings = [c for c in fake_httpx.calls if "sendChatAction" in c["url"]]
    assert len(sends) == 3                       # three chunks delivered
    assert len(typings) == 2                     # a typing indicator before each later chunk
    assert len(recorded_sleep) == 2              # and a paced pause before each
    assert all(2.0 <= s <= 3.0 for s in recorded_sleep)
    # Order: chunk, (typing, chunk) x2 — a later chunk never overtakes an earlier one.
    seq = [("send" if "sendMessage" in c["url"] else "typing")
           for c in fake_httpx.calls
           if "sendMessage" in c["url"] or "sendChatAction" in c["url"]]
    assert seq == ["send", "typing", "send", "typing", "send"]


@pytest.mark.asyncio
async def test_telegram_group_is_never_paced(fake_httpx, recorded_sleep):
    cfg = ChannelConfig(token="BOT123", secret="sek", max_chars=40, chunk_pacing=ON)
    await TelegramChannel(cfg).send(GROUP_TG, OutboundMessage(text=THREE_CHUNK_TEXT))
    assert len([c for c in fake_httpx.calls if "sendMessage" in c["url"]]) == 3
    assert [c for c in fake_httpx.calls if "sendChatAction" in c["url"]] == []
    assert recorded_sleep == []


@pytest.mark.asyncio
async def test_telegram_disabled_by_default_no_pacing(fake_httpx, recorded_sleep):
    await TelegramChannel(TG).send(PRIVATE_TG, OutboundMessage(text=THREE_CHUNK_TEXT))
    assert len([c for c in fake_httpx.calls if "sendMessage" in c["url"]]) == 3
    assert [c for c in fake_httpx.calls if "sendChatAction" in c["url"]] == []
    assert recorded_sleep == []


@pytest.mark.asyncio
async def test_telegram_pace_false_opts_out(fake_httpx, recorded_sleep):
    cfg = ChannelConfig(token="BOT123", secret="sek", max_chars=40, chunk_pacing=ON)
    await TelegramChannel(cfg).send(PRIVATE_TG,
                                    OutboundMessage(text=THREE_CHUNK_TEXT, pace=False))
    assert len([c for c in fake_httpx.calls if "sendMessage" in c["url"]]) == 3
    assert [c for c in fake_httpx.calls if "sendChatAction" in c["url"]] == []
    assert recorded_sleep == []


@pytest.mark.asyncio
async def test_telegram_single_chunk_never_paces(fake_httpx, recorded_sleep):
    cfg = ChannelConfig(token="BOT123", secret="sek", max_chars=40, chunk_pacing=ON)
    await TelegramChannel(cfg).send(PRIVATE_TG, OutboundMessage(text="short"))
    assert len([c for c in fake_httpx.calls if "sendMessage" in c["url"]]) == 1
    assert [c for c in fake_httpx.calls if "sendChatAction" in c["url"]] == []
    assert recorded_sleep == []


@pytest.mark.asyncio
async def test_evolution_private_paces_between_chunks(fake_httpx, recorded_sleep):
    cfg = ChannelConfig(base_url="http://evo:8080/", token="APIKEY", instance="inst1",
                        max_chars=40, chunk_pacing=ON)
    await EvolutionChannel(cfg).send(PRIVATE_WA, OutboundMessage(text=THREE_CHUNK_TEXT))
    sends = [c for c in fake_httpx.calls if "sendText" in c["url"]]
    typings = [c for c in fake_httpx.calls if "sendPresence" in c["url"]]
    assert len(sends) == 3
    assert len(typings) == 2
    assert len(recorded_sleep) == 2


@pytest.mark.asyncio
async def test_evolution_group_is_never_paced(fake_httpx, recorded_sleep):
    cfg = ChannelConfig(base_url="http://evo:8080/", token="APIKEY", instance="inst1",
                        max_chars=40, chunk_pacing=ON, accept_groups=True)
    await EvolutionChannel(cfg).send(GROUP_WA, OutboundMessage(text=THREE_CHUNK_TEXT))
    assert len([c for c in fake_httpx.calls if "sendText" in c["url"]]) == 3
    assert [c for c in fake_httpx.calls if "sendPresence" in c["url"]] == []
    assert recorded_sleep == []


@pytest.mark.asyncio
async def test_evolution_disabled_by_default_no_pacing(fake_httpx, recorded_sleep):
    await EvolutionChannel(EVO).send(PRIVATE_WA, OutboundMessage(text=THREE_CHUNK_TEXT))
    assert len([c for c in fake_httpx.calls if "sendText" in c["url"]]) == 3
    assert [c for c in fake_httpx.calls if "sendPresence" in c["url"]] == []
    assert recorded_sleep == []
