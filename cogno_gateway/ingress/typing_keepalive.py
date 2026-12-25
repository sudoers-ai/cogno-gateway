"""
cogno_gateway.ingress.typing_keepalive — "typing…" for as long as one turn takes.

A provider takes the indicator down a few seconds after it goes up, and a turn often takes longer.
:class:`TypingKeepalive` puts it up again until the turn ends. Open it only where a turn WILL run: the
indicator is a promise that an answer is coming.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Callable, Optional

from cogno_gateway.ingress.window import seconds

__all__ = ["TypingKeepalive"]


class TypingKeepalive:
    """``async with TypingKeepalive(channel, recipient, enabled=…, interval_s=…):`` around one turn.

    Calls ``channel.send_typing`` on entry and then every ``interval_s``, until the block ends in whatever way.
    ``interval_s`` is a little less than the provider keeps the indicator up (Telegram: about five seconds);
    zero, a negative or a value that is no number raises ``ValueError``, because it would call the provider
    without a pause.

    It is best effort. A channel without ``send_typing`` is not called, and one that raises, or answers
    ``False`` because it cannot type, is not called again. Nothing here reaches the turn."""

    def __init__(self, channel: Any, recipient: str, *, enabled: bool, interval_s: float,
                 now: "Optional[Callable[[], float]]" = None) -> None:
        send_typing = getattr(channel, "send_typing", None)
        self._send_typing: Any = send_typing if callable(send_typing) else None
        self._recipient = recipient
        self._enabled = bool(enabled) and self._send_typing is not None
        self._interval = seconds("interval_s", interval_s)
        if self._interval <= 0:
            raise ValueError("interval_s must be positive")
        self._now: "Callable[[], float]" = now if now is not None else time.monotonic
        self._task: "Optional[asyncio.Task[None]]" = None

    async def __aenter__(self) -> "TypingKeepalive":
        if self._enabled:
            self._task = asyncio.ensure_future(self._loop())
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            # ``asyncio.wait`` does not raise the keepalive's own cancellation, and does raise one aimed at
            # the turn. Awaiting the task inside an ``except`` would swallow both.
            await asyncio.wait({task})
        return False

    async def _loop(self) -> None:
        try:
            while True:
                started = self._now()
                try:
                    shown = await self._send_typing(self._recipient)
                except Exception:  # noqa: BLE001 — the indicator never breaks the turn
                    return
                if shown is False:
                    return
                # The indicator expires counting from when it went UP, and one provider only answers when
                # it is about to: what is left to wait is the interval less the time of the call.
                await asyncio.sleep(max(0.0, self._interval - (self._now() - started)))
        except asyncio.CancelledError:
            return
