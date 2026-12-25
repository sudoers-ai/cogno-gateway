"""
cogno_gateway.relay — messages to people who did not just write, and the people who answer in the
agent's place.

A channel adapter sends one message to one address. This package is what a host needs around it when the
message is not the reply of a turn:

* :mod:`~cogno_gateway.relay.delivery` — what became of a send: sent, rehearsed, not sent, or unknown;
* :mod:`~cogno_gateway.relay.notifier` — a notice, a file or a poll to a person or a room;
* :mod:`~cogno_gateway.relay.preferred` — one person on several channels, and one message to them;
* :mod:`~cogno_gateway.relay.handoff` — a conversation goes to a person, and comes back;
* :mod:`~cogno_gateway.relay.wording` — the sentences of that conversation, chosen by the host;
* :mod:`~cogno_gateway.relay.send_ledger` — somebody of the team answers from their own phone, and the
  agent waits;
* :mod:`~cogno_gateway.relay.records` — a contact passed to the sales team, and who took it;
* :mod:`~cogno_gateway.relay.media` — a file behind a link that serves it once.

Three rules hold in all of them. Nothing is sent without a recipient the caller resolved. A send that
failed, or whose answer was lost, is never reported as delivered, and one that may have arrived is never
sent again on its own (but for the notice that begins a conversation, and :mod:`~cogno_gateway.relay.handoff`
says why). No text of a message, address, name or exception text enters a log line.

Nothing here reads an environment variable, opens a connection of its own or knows a language: the store,
the registry of channels, the wording and the limits are the host's, and arrive as arguments. Import from
the modules; this file exports nothing.
"""
