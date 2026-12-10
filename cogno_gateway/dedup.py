"""
cogno_gateway.dedup — the identity of one inbound delivery.

A messaging provider re-delivers a webhook on a timeout or a non-2xx response, so
the same logical message can arrive more than once. ``dedup_key`` builds the stable
string a host uses to recognize a repeat and run the turn only once. It is pure
string composition — no state, no I/O, no clock — and the host pairs it with an
idempotency store (``cogno-sync``) that remembers the keys it has seen.

**The key is persisted**, so its shape is a compatibility contract: a store holds
keys across a restart, and a key that changed between two versions would read every
in-flight delivery as new and run it a second time. The composition here must stay
byte-for-byte stable; ``tests/unit/test_dedup.py`` pins it with golden vectors.

**Why a repeat costs more than tokens.** A tool that writes — books a slot, records
an entry — has no undo, so running a turn twice can duplicate a side effect that the
customer then has to unwind. Re-deliveries are rare, but the damage is asymmetric,
which is why the guard exists even though the retry rate is low.
"""

from __future__ import annotations


def dedup_key(tenant_id: str, channel: str, message_id: str, *,
              sender: str = "", variant: str = "") -> str:
    """Return the identity of ONE inbound delivery. An empty ``message_id`` yields
    ``""`` — the caller reads that as "not deduplicable" and processes the delivery,
    because there is nothing to compare.

    The key carries ``tenant_id`` AND ``channel``: provider message ids are unique per
    provider, not globally, and two tenants on the same provider can legitimately see
    the same id — collapsing them would silently drop a real message.

    ``sender`` is not optional in practice. Some providers number messages PER CHAT,
    so contact A's first message and contact B's first message both carry
    ``message_id=1``. Keyed on tenant+channel alone, B's message reads as a duplicate
    of A's and is dropped for the whole claim window — B never gets an answer.
    (Providers that mint a globally unique id per message never collide, which is why
    a single-channel test would not reveal this.)

    ``variant`` distinguishes deliveries that legitimately share a ``message_id``. On
    some providers a button tap reports the id of the BOT's message — the one carrying
    the keyboard — so every tap on the same card collides; tapping one option and then
    another on a confirmation would silence the second. The tapped payload is what
    makes them different deliveries.
    """
    if not message_id:
        return ""
    parts = [tenant_id, (channel or "").lower(), sender or "", message_id]
    if variant:
        parts.append(variant)
    return ":".join(parts)
