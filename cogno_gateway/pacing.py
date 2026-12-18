"""
cogno_gateway.pacing — a short human pause between the chunks of a long PRIVATE reply.

A reply too long for one message is split into chunks (``cogno_gateway.chunker``), and by default
every chunk leaves at once. This module lets a host ask for a short, human pause BETWEEN chunks,
with the "typing…" indicator showing during it, so a multi-part reply reads as if it were being
written rather than pasted all at once. It is OFF by default: a host opts in through
``ChannelConfig.chunk_pacing`` and can still exclude a single message through
``OutboundMessage.pace``.

The rules it encodes:

* the FIRST chunk leaves immediately — the contact waits for nothing to see the reply begin;
* each later chunk is preceded by a pause in ``[min_seconds, max_seconds]``, scaled by that
  chunk's size (a longer part "takes longer to type");
* the pauses are bounded by ``total_budget_seconds``, measured on the WALL CLOCK — once the real
  elapsed pacing of the turn reaches the budget the remaining chunks leave with no pause, so a
  many-part reply can never stall the turn (and a slow "typing…" indicator can never push it past
  the budget: the indicator runs in parallel with each pause, never added on top of it);
* PRIVATE conversations only — a group send is paced exactly as before (not at all); the channel
  decides "group" from the recipient and passes no pacing for one;
* nothing here sends anything. It computes the gaps and sleeps them; the channel shows the
  indicator (its own ``send_typing``) and sends each chunk. The sleep goes through a module seam
  (``_sleep``) so a test can pace the clock with no real wall-clock wait.

Order is preserved by construction: the driver ``await``s each pause and each send in sequence, so
a second message a host sends after this one (for example a text that follows a voice note) can
never overtake a chunk still waiting on its pause.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional

#: Module seam so a test can pace the clock without a real sleep. Looked up at call time (through
#: :func:`_pause`), so monkeypatching ``cogno_gateway.pacing._sleep`` takes effect everywhere.
_sleep = asyncio.sleep


@dataclass(frozen=True)
class ChunkPacing:
    """How a PRIVATE reply's chunks are paced — host-set via ``ChannelConfig.chunk_pacing``.

    The default is DISABLED, which is byte-for-byte the behaviour before this existed (every chunk
    leaves at once, no indicator between them). ``min_seconds``/``max_seconds`` bound the pause
    before each later chunk (scaled by that chunk's size), and ``total_budget_seconds`` caps their
    sum, so pacing can never add more than that to a turn however many chunks there are."""

    enabled: bool = False
    min_seconds: float = 2.0
    max_seconds: float = 3.0
    total_budget_seconds: float = 10.0


async def _pause(seconds: float) -> None:
    """Sleep ``seconds`` through the module seam (so a test paces the clock, no real wait)."""
    await _sleep(seconds)


async def _guarded_typing(show_typing: Callable[[], Awaitable[object]]) -> None:
    """Fire the indicator, swallowing any failure — it is best-effort and must never raise into
    the turn. ``Exception`` only, so a cancellation (``BaseException``) still cancels the task."""
    try:
        await show_typing()
    except Exception:  # noqa: BLE001 — the indicator is best-effort; the send proceeds
        pass


async def _pace(seconds: float, show_typing: Callable[[], Awaitable[object]]) -> None:
    """Pause ``seconds`` (the interval) with the "typing…" indicator running IN PARALLEL.

    The indicator is fired as its own task, so it never blocks the pause: the pause IS the
    interval, and the indicator is bounded by it. We wait only for the pause; a slower
    indicator — a channel whose presence call answers after seconds, as Evolution's does — is
    left pending and cancelled, so a later chunk never costs the indicator's latency ON TOP of
    its pause (which is what let a many-part reply blow past the budget). The pause runs as a
    task too, so awaiting it yields to the loop and the indicator gets to fire even when a test
    paces the clock with an instant ``_sleep``. ``asyncio.wait`` (not ``wait_for``) never raises
    on a timeout and never cancels for us, so we cancel the leftover ourselves and reap it; the
    indicator's own failure is swallowed by :func:`_guarded_typing`."""
    typing_task = asyncio.ensure_future(_guarded_typing(show_typing))
    pause_task = asyncio.ensure_future(_pause(seconds))
    try:
        await pause_task
    finally:
        if not typing_task.done():
            typing_task.cancel()
        await asyncio.wait({typing_task})


def resolve(config_pacing: ChunkPacing, *, is_private: bool, pace: bool) -> Optional[ChunkPacing]:
    """The pacing to apply to THIS send, or ``None`` to send every chunk at once.

    The host's :class:`ChunkPacing` is returned only when all three hold: it is ``enabled``, the
    recipient is a PRIVATE chat (``is_private`` — a group is never paced), and the message did not
    opt out (``pace`` is :attr:`OutboundMessage.pace`). Otherwise ``None``. The single place those
    conditions meet, so every channel decides pacing identically and differs only in how it reads
    "private" from a recipient."""
    if config_pacing.enabled and is_private and pace:
        return config_pacing
    return None


def gap_seconds(next_len: int, max_chars: int, pacing: ChunkPacing) -> float:
    """The pause before a chunk of ``next_len`` characters: ``min_seconds`` for a short chunk,
    rising to ``max_seconds`` for one at ``max_chars``, clamped to that band. A degenerate band
    (``max`` ≤ ``min``) or a non-positive ``max_chars`` yields ``min_seconds``."""
    lo = max(0.0, pacing.min_seconds)
    hi = max(lo, pacing.max_seconds)
    if hi == lo or max_chars <= 0:
        return lo
    frac = min(1.0, max(0.0, next_len / max_chars))
    return lo + (hi - lo) * frac


def gaps_for(chunks: list[str], max_chars: int, pacing: ChunkPacing) -> list[float]:
    """The pause to wait BEFORE each chunk, aligned with ``chunks``.

    ``gaps[0]`` is always ``0.0`` — the first chunk leaves immediately. Each later gap is
    :func:`gap_seconds` for that chunk, trimmed so the running total never passes
    ``total_budget_seconds``; once the budget is spent the rest are ``0.0``."""
    gaps = [0.0]
    spent = 0.0
    budget = max(0.0, pacing.total_budget_seconds)
    for chunk in chunks[1:]:
        remaining = budget - spent
        want = gap_seconds(len(chunk), max_chars, pacing) if remaining > 0 else 0.0
        g = max(0.0, min(want, remaining))
        gaps.append(g)
        spent += g
    return gaps


async def send_paced(
    chunks: list[str],
    *,
    max_chars: int,
    pacing: Optional[ChunkPacing],
    send_chunk: Callable[[int, str], Awaitable[None]],
    show_typing: Callable[[], Awaitable[object]],
) -> None:
    """Send each chunk through ``send_chunk(index, chunk)``, pausing before each later chunk with
    the typing indicator running IN PARALLEL with the pause (``show_typing()``, see :func:`_pace`).
    The first chunk leaves at once.

    ``pacing`` is ``None`` or disabled → send every chunk back-to-back, with no indicator and no
    sleep — exactly the loop before this existed. The channel decides PRIVATE vs group and passes
    ``None`` for a group (and for an opted-out message). A ``show_typing`` failure never matters:
    it is best-effort, and the send proceeds regardless.

    The budget is a WALL-CLOCK ceiling, read from ``loop.time()`` rather than from the nominal sum
    of the gaps: once the real elapsed time of the paced turn reaches ``total_budget_seconds`` the
    remaining chunks leave with no pause, so a slow channel can never stall the turn past it."""
    active = pacing if (pacing is not None and pacing.enabled) else None
    gaps = gaps_for(chunks, max_chars, active) if active is not None else None
    budget = max(0.0, active.total_budget_seconds) if active is not None else 0.0
    loop = asyncio.get_running_loop()
    started = loop.time()
    for i, chunk in enumerate(chunks):
        if gaps is not None and gaps[i] > 0 and loop.time() - started < budget:
            await _pace(gaps[i], show_typing)
        await send_chunk(i, chunk)
