"""
cogno_gateway.rooms — what a deployment remembers about a group ROOM, and what it does with it.

A room is one group chat of one tenant on one channel. Its members' messages are other people's
text, so everything here is written around one rule: **nothing of one tenant or of one room is read,
counted or deleted through another's key**. The tenant and the room are required arguments of every
door, an id can never be mistaken for two (:mod:`~cogno_gateway.rooms.keys`), and a purge checks each
key exactly before it deletes it.

* :mod:`~cogno_gateway.rooms.keys` — the key of everything a room keeps, and the table of key
  families a purge walks;
* :mod:`~cogno_gateway.rooms.buffer` — the room's recent lines, the ids of the bot's own messages,
  the off-topic counter and the pause, and one-shot values per member; in memory and over Redis;
* :mod:`~cogno_gateway.rooms.helpers` — the best-effort doors a turn uses, and the bot's own line;
* :mod:`~cogno_gateway.rooms.history` — the long store a room may opt into, its retention and its
  erasure;
* :mod:`~cogno_gateway.rooms.lock` — counting a call that found the room busy;
* :mod:`~cogno_gateway.rooms.offtopic` — pausing whoever keeps leaving the subject;
* :mod:`~cogno_gateway.rooms.mentions` — who a message may @-mention, where the mark goes, and what the
  bot's own mention reads as.

Every number (how many lines, for how long), every word a person reads and every role name comes from
the host: there is no default to inherit by accident. Import each module by its path.
"""
