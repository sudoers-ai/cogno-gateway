"""Evolution (WhatsApp) group chats, 0.1.28: members joined a room → ``MessageKind.GROUP_JOIN``.

Evolution forwards Baileys' ``group-participants.update``; the parse emits a GROUP_JOIN only for
``action == "add"``. ``data.id`` is the room JID (``…@g.us``) and ``data.participants`` the JIDs
that joined, surfaced VERBATIM — each a ``JoinedMember`` with an empty ``name`` (this event carries
no display name, unlike Telegram's join).

Behind ``accept_groups`` like every other group shape. The pure parser cannot know the bot's own
JID (the same limit as ``mentions_bot``), so the bot's own arrival is surfaced too and the HOST
drops its own id against the ``bot_lid`` it stores. ``author`` stays empty and no ``raw`` is
attached: the event carries only the room and the joined members, never who added them.

Every id and number below is synthetic.
"""

from __future__ import annotations

import pytest

from cogno_gateway import (
    ChannelConfig,
    EvolutionChannel,
    GroupJoin,
    InboundMessage,
    JoinedMember,
    MessageKind,
)

ROOM = "120363000000000001@g.us"
ALICE = "5511900000011@s.whatsapp.net"
BOB = "5511900000012@s.whatsapp.net"
BOT = "5511900000002@s.whatsapp.net"


def _cfg(accept_groups: bool = True) -> ChannelConfig:
    return ChannelConfig(base_url="http://evo.invalid:8080/", token="APIKEY", instance="inst-x",
                         accept_groups=accept_groups)


def _event(action: str, participants, group: str = ROOM) -> dict:
    return {"event": "group-participants.update",
            "data": {"id": group, "action": action, "participants": participants,
                     "author": "5511900000001@s.whatsapp.net"}}


def test_one_participant_added_is_a_group_join():
    got = EvolutionChannel(_cfg()).parse_inbound(_event("add", [ALICE]))
    assert got == InboundMessage(
        channel="whatsapp", sender=ROOM, kind=MessageKind.GROUP_JOIN, conversation_id=ROOM,
        group_join=GroupJoin(members=(JoinedMember(user_id=ALICE, name=""),)))


def test_several_added_at_once_are_one_event_in_order():
    got = EvolutionChannel(_cfg()).parse_inbound(_event("add", [ALICE, BOB]))
    assert got.group_join.members == (JoinedMember(user_id=ALICE), JoinedMember(user_id=BOB))


def test_the_join_carries_only_the_room_and_members():
    got = EvolutionChannel(_cfg()).parse_inbound(_event("add", [ALICE]))
    assert (got.sender, got.conversation_id) == (ROOM, ROOM)
    assert got.author == "" and got.raw == {} and got.message_id == ""


def test_the_bots_own_jid_is_surfaced_for_the_host_to_drop():
    """The pure parser cannot know its own JID, so the bot's arrival is surfaced verbatim; the
    host drops its own id (it stores ``bot_lid``), the same rule as ``mentions_bot``."""
    got = EvolutionChannel(_cfg()).parse_inbound(_event("add", [BOT, ALICE]))
    assert got.group_join.members == (JoinedMember(user_id=BOT), JoinedMember(user_id=ALICE))


@pytest.mark.parametrize("action", ["remove", "promote", "demote"])
def test_a_non_add_action_never_becomes_a_join(action):
    assert EvolutionChannel(_cfg()).parse_inbound(_event(action, [ALICE])) is None


def test_with_the_switch_off_the_join_drops():
    assert EvolutionChannel(_cfg(accept_groups=False)).parse_inbound(_event("add", [ALICE])) is None


@pytest.mark.parametrize("payload", [
    _event("add", []),                                  # nobody
    _event("add", [""]),                                # an empty jid
    _event("add", "not-a-list"),                        # shapeless participants
    _event("add", [ALICE], group="5511900000011@s.whatsapp.net"),  # a 1:1 jid, not @g.us
    {"event": "group-participants.update", "data": {}},  # no action
    {"event": "group-participants.update"},             # no data
], ids=["empty", "empty-jid", "shapeless", "not-a-group", "no-action", "no-data"])
def test_shapes_that_are_not_a_join_drop(payload):
    assert EvolutionChannel(_cfg()).parse_inbound(payload) is None


ALICE_LID = "111111111111111@lid"
BOB_LID = "222222222222222@lid"


def test_an_object_participant_yields_the_phone_jid():
    """This server version sends each participant as an object; the member routes by `phoneNumber`
    (a phone JID), never the dict's `repr`, and never the `@lid`."""
    obj = {"id": ALICE_LID, "phoneNumber": ALICE, "lid": ALICE_LID, "admin": None}
    got = EvolutionChannel(_cfg()).parse_inbound(_event("add", [obj]))
    assert got.group_join.members == (JoinedMember(user_id=ALICE, name=""),)


def test_an_object_with_the_phone_jid_only_in_id_still_resolves():
    """When `phoneNumber` is absent/not a phone JID, `id` is tried next."""
    obj = {"id": BOB, "lid": BOB_LID}
    got = EvolutionChannel(_cfg()).parse_inbound(_event("add", [obj]))
    assert got.group_join.members == (JoinedMember(user_id=BOB),)


def test_an_object_with_only_a_lid_address_is_not_a_member():
    """No phone JID anywhere → not routable → dropped; a lone such object is not a join."""
    obj = {"id": ALICE_LID, "phoneNumber": ALICE_LID, "lid": ALICE_LID}
    assert EvolutionChannel(_cfg()).parse_inbound(_event("add", [obj])) is None


def test_a_non_string_non_object_item_is_dropped():
    """A nested list (or any other non-string, non-dict item) is never `str()`-ed into a member."""
    assert EvolutionChannel(_cfg()).parse_inbound(_event("add", [[1]])) is None


def test_a_mix_of_string_and_object_keeps_both_in_order():
    """A string stays verbatim; an object resolves to its phone JID; order is preserved."""
    obj = {"id": BOB_LID, "phoneNumber": BOB, "lid": BOB_LID}
    got = EvolutionChannel(_cfg()).parse_inbound(_event("add", [ALICE, obj]))
    assert got.group_join.members == (JoinedMember(user_id=ALICE), JoinedMember(user_id=BOB))


def test_a_string_participant_is_kept_byte_for_byte():
    """The string path is unchanged: the id is the exact bytes that arrived, no normalization."""
    got = EvolutionChannel(_cfg()).parse_inbound(_event("add", [ALICE]))
    assert got.group_join.members[0].user_id == ALICE


def test_a_messages_upsert_event_is_unaffected():
    """The new branch keys on the event name only, so a plain text message still parses as text."""
    upsert = {"event": "messages.upsert", "data": {
        "key": {"id": "X1", "fromMe": False, "remoteJid": "5511900000011@s.whatsapp.net"},
        "messageType": "conversation", "message": {"conversation": "oi"}}}
    got = EvolutionChannel(_cfg()).parse_inbound(upsert)
    assert got.kind is MessageKind.TEXT and got.group_join is None
