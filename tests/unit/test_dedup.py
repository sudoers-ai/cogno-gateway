"""The inbound-delivery dedup key: its shape, and the byte-for-byte contract.

``dedup_key`` is pure string composition, but its output is PERSISTED by the host (a
claim stored in an idempotency store survives a restart). So the test that matters most
is not a property — it is a frozen table of golden vectors. If the composition ever
drifts by a byte, every claim written by the previous version reads as a new delivery
after a deploy, and the turn runs a second time inside the re-delivery window.

The golden table below was captured from the key as it shipped before this module existed
(same ``":".join`` composition, lowercased channel, empty-id short-circuit). Changing any
value here is changing a persisted contract: do it only on a deliberate migration.
"""

from __future__ import annotations

from cogno_gateway import dedup_key
from cogno_gateway.dedup import dedup_key as dedup_key_direct


# ── the byte-for-byte contract (golden vectors) ──────────────────────────────────────
# (tenant_id, channel, message_id, kwargs) -> exact key string.
GOLDEN = [
    (("t1", "telegram", "42"), {}, "t1:telegram::42"),
    (("t2", "telegram", "42"), {}, "t2:telegram::42"),
    (("t1", "whatsapp", "42"), {}, "t1:whatsapp::42"),
    (("t1", "TELEGRAM", "42"), {}, "t1:telegram::42"),           # channel lowercased
    (("t1", "telegram", ""), {}, ""),                            # no id → not deduplicable
    (("t1", "telegram", "1"), {"sender": "chatA"}, "t1:telegram:chatA:1"),
    (("t1", "telegram", "1"), {"sender": "chatB"}, "t1:telegram:chatB:1"),
    (("t1", "telegram", "42"), {"sender": "c", "variant": "cancel"}, "t1:telegram:c:42:cancel"),
    (("t1", "telegram", "42"), {"sender": "c", "variant": "confirm"}, "t1:telegram:c:42:confirm"),
    (("acme", "telegram", "m1"), {"sender": "5550000"}, "acme:telegram:5550000:m1"),
    (("acme", "whatsapp_cloud", "wamid.ABC"), {"sender": "5550000", "variant": "confirm"},
     "acme:whatsapp_cloud:5550000:wamid.ABC:confirm"),
    (("tenant-x", "", "mid7"), {}, "tenant-x:::mid7"),           # empty channel stays empty
    (("tenant-x", "Telegram", "mid7"), {"sender": "", "variant": ""}, "tenant-x:telegram::mid7"),
    (("t", "c", "m"), {"sender": "s", "variant": "v"}, "t:c:s:m:v"),
    # a colon inside a field is NOT escaped — the separator is ambiguous by design, and
    # that ambiguity is itself part of the frozen contract
    (("t:colon", "ch", "m:id"), {"sender": "se:nder", "variant": "va:r"},
     "t:colon:ch:se:nder:m:id:va:r"),
]


def test_golden_vectors_are_byte_for_byte_stable():
    """THE test. Each produced key must equal the stored string exactly. A single changed
    byte breaks deduplication across a restart: claims written before the change no longer
    match, so an in-flight re-delivery runs the turn twice.

    Mutation: change the separator, the lowercasing, or the field order and this dies."""
    for args, kwargs, expected in GOLDEN:
        got = dedup_key(*args, **kwargs)
        assert got == expected, f"dedup_key{args} {kwargs} -> {got!r}, expected {expected!r}"


def test_the_package_export_is_the_same_function():
    """The host imports the key by its public name; the re-export and the module must agree."""
    assert dedup_key is dedup_key_direct


# ── the shape, stated as behaviour (not just frozen strings) ─────────────────────────
def test_the_key_separates_tenants_and_channels():
    """Provider ids are unique per PROVIDER, not globally: two tenants on the same provider
    can legitimately carry the same id, and collapsing them is a silent lost message."""
    assert dedup_key("t1", "telegram", "42") != dedup_key("t2", "telegram", "42")
    assert dedup_key("t1", "telegram", "42") != dedup_key("t1", "whatsapp", "42")
    assert dedup_key("t1", "TELEGRAM", "42") == dedup_key("t1", "telegram", "42")
    # nothing to compare → not deduplicable, and the caller must process
    assert dedup_key("t1", "telegram", "") == ""


def test_the_key_separates_senders():
    """Some providers number messages PER CHAT, so two contacts' first messages both carry
    ``message_id=1``. Without the sender, the second reads as a duplicate of the first and is
    dropped for the whole claim window — that contact never gets an answer."""
    assert dedup_key("t1", "telegram", "1", sender="chatA") != \
        dedup_key("t1", "telegram", "1", sender="chatB")


def test_two_taps_on_the_same_card_are_two_deliveries():
    """A button tap can report the id of the bot's own message, so every tap on one card
    shares it. Tapping one option and then another on a confirmation would silence the second;
    the tapped payload (``variant``) is what makes them distinct. The same tap twice is still
    one delivery (double-tap protection)."""
    assert dedup_key("t1", "telegram", "42", sender="c", variant="cancel") != \
        dedup_key("t1", "telegram", "42", sender="c", variant="confirm")
    assert dedup_key("t1", "telegram", "42", sender="c", variant="confirm") == \
        dedup_key("t1", "telegram", "42", sender="c", variant="confirm")


def test_an_empty_message_id_short_circuits_before_any_other_field():
    """Even with a sender and a variant present, an empty id is 'not deduplicable' — the
    caller processes, because there is nothing to compare."""
    assert dedup_key("t1", "telegram", "", sender="s", variant="v") == ""
