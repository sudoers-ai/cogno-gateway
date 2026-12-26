"""
cogno_gateway.rooms.live — a bot that may speak in a group room without being called, and when it does not.

It is a PROACTIVE turn: it costs like any other, many people read it, and nobody asked for it. So this package
is made of brakes, and each of them, when in doubt, is on.

* :mod:`~cogno_gateway.rooms.live.turn` — the door: :class:`~cogno_gateway.rooms.live.turn.Unasked` hears
  every line and decides, step by step, whether one of them is answered. It returns the mode it spoke in or
  ONE closed reason for its silence;
* :mod:`~cogno_gateway.rooms.live.modes` — is there a reason to speak at all, and which one: pure functions;
* :mod:`~cogno_gateway.rooms.live.brakes` — what a room remembers: who asked for silence, how many attempts
  the day and the hour had, what the bot last said on its own;
* :mod:`~cogno_gateway.rooms.live.limits` — every ceiling, all of them the host's and none with a default;
* :mod:`~cogno_gateway.rooms.live.reader`, :mod:`~cogno_gateway.rooms.live.words` and
  :mod:`~cogno_gateway.rooms.live.portuguese` — what a line says: the closed lists of one language, no model.

Import each module by its path.
"""
