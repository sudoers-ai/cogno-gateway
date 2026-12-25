"""
cogno_gateway.groups — the rooms of a tenant and the door a group message passes.

The adapters say which room a message came from, who wrote it and whether it calls the bot. This package
holds what an application decides with that before a turn runs, in three parts, imported by their path:

* :mod:`~cogno_gateway.groups.registry`: the rooms and their policy, and how a room registers itself, closed;
* :mod:`~cogno_gateway.groups.members`: who is known to be in a room, and the import that links contacts to it;
* :mod:`~cogno_gateway.groups.door`: which rooms are open, who may call the bot, and the room's daily cap.

It runs no turn, reads no environment variable and opens no connection: the store, the ledger, the directory
and every rule that belongs to the application come in as arguments.
"""
