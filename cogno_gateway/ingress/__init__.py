"""
cogno_gateway.ingress — from an accepted webhook to the door of the turn.

The adapters say what one delivery IS (``verify`` + ``parse_inbound``). This package holds what a host
needs between that and running a turn: which company and channel a webhook key opens, which conversation a
message belongs to, who the sender is, and when a burst of short messages is one thought.

* :mod:`~cogno_gateway.ingress.ids` — the conversation key, one derivation for whoever reads and whoever
  writes;
* :mod:`~cogno_gateway.ingress.capabilities` — what a channel can show, fetch or react to, how it proves a
  delivery, and what a message says about itself;
* :mod:`~cogno_gateway.ingress.ceiling` — how much of what one sender wrote is read;
* :mod:`~cogno_gateway.ingress.deliveries` — the state of one delivery, its log marks, its hand-over to a
  background task;
* :mod:`~cogno_gateway.ingress.window` — the short wait that joins a burst into one turn;
* :mod:`~cogno_gateway.ingress.typing_keepalive` — the "typing…" indicator for the length of a turn;
* :mod:`~cogno_gateway.ingress.webhook_keys` — the key in the webhook's path: minting and comparing it;
* :mod:`~cogno_gateway.ingress.registry` — webhook key → company and live channel;
* :mod:`~cogno_gateway.ingress.stored` — the stored row a live channel is built from;
* :mod:`~cogno_gateway.ingress.directory` — sender → known contact;
* :mod:`~cogno_gateway.ingress.votes` — a poll vote in the poll's own words;
* :mod:`~cogno_gateway.ingress.factory` — stored row → adapter → registry, at start-up and live.

No server, no database and no environment variable is read here: stores are protocols, and every switch is
an argument. **What is not known is refused**: a key that nobody configured, or that two channels claim,
opens nothing, a channel with no secret rejects its deliveries, and an id that would make two conversations
share a key raises. The options that relax a rule are named after what they give up.
"""
