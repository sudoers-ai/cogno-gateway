"""Telegram group chats, 0.1.28: members OTHER than this bot joined a room, as one closed event.

A host that greets the newcomers of the day needs to be told who joined. Two Telegram shapes say
it, and the parse folds both into ``MessageKind.GROUP_JOIN`` with an ``InboundMessage.group_join``
of one or more ``JoinedMember``:

* a ``chat_member`` update — another member's status changed. It is the ONLY shape that reports a
  join by INVITE LINK (Telegram posts no service message for one), and it arrives only to a bot
  that is an administrator. Only a transition from absent INTO the room is a join;
* the ``new_chat_members`` service message — people added to the room.

``sender`` and ``conversation_id`` are the room; ``author`` stays empty (who added them is not
carried); each member's ``name`` is the display name, the one piece of third-party text the event
carries, never a log value. This bot's own arrival is NEVER a GROUP_JOIN — it is a MEMBERSHIP.

Every name, id and handle below is invented.
"""

from __future__ import annotations

import dataclasses

import pytest

from cogno_gateway import (
    ChannelConfig,
    GroupJoin,
    InboundMessage,
    JoinedMember,
    MessageKind,
    TelegramChannel,
)

BOT_ID = 7000001
HANDLE = "assistente_teste_bot"
ROOM = -1001234567890
ADDER = 5550001
ALICE = 5550002
BOB = 5550003


def _on(**over) -> TelegramChannel:
    cfg = dict(token=f"{BOT_ID}:SEGREDO-INVENTADO", secret="sek", accept_groups=True,
               bot_username=f"@{HANDLE}")
    cfg.update(over)
    return TelegramChannel(ChannelConfig(**cfg))


def _off() -> TelegramChannel:
    return TelegramChannel(ChannelConfig(token=f"{BOT_ID}:SEGREDO-INVENTADO", secret="sek"))


def _bot() -> dict:
    return {"id": BOT_ID, "is_bot": True, "first_name": "Assistente", "username": HANDLE}


def _person(uid: int = ALICE, first: str = "Alice", **extra) -> dict:
    user = {"id": uid, "is_bot": False, "first_name": first}
    user.update(extra)
    return user


def _chat(room: int = ROOM, chat_type: str = "supergroup", **extra) -> dict:
    chat = {"id": room, "type": chat_type, "title": "Turma Inventada"}
    chat.update(extra)
    return chat


def _chat_member(*, user=None, new_status="member", old_status="left",
                 chat=None, new_extra=None, old_extra=None) -> dict:
    new = {"user": user if user is not None else _person(), "status": new_status}
    new.update(new_extra or {})
    old = {"user": user if user is not None else _person(), "status": old_status}
    old.update(old_extra or {})
    return {"update_id": 3, "chat_member": {
        "chat": chat if chat is not None else _chat(), "from": _person(ADDER), "date": 1,
        "old_chat_member": old, "new_chat_member": new}}


def _service(chat=None, message_id: int = 9, **fields) -> dict:
    msg = {"message_id": message_id, "date": 1, "chat": chat if chat is not None else _chat(),
           "from": _person(ADDER)}
    msg.update(fields)
    return {"update_id": 2, "message": msg}


# ── chat_member: one person joins ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("new_status,new_extra", [
    ("member", None), ("administrator", None), ("creator", None),
    ("restricted", {"is_member": True}),
], ids=["member", "administrator", "creator", "restricted-member"])
@pytest.mark.parametrize("old_status,old_extra", [
    ("left", None), ("kicked", None), ("restricted", {"is_member": False}),
], ids=["was-left", "was-kicked", "was-restricted-out"])
def test_a_person_moving_into_the_room_is_a_group_join(new_status, new_extra, old_status, old_extra):
    got = _on().parse_inbound(_chat_member(new_status=new_status, new_extra=new_extra,
                                           old_status=old_status, old_extra=old_extra))
    assert got == InboundMessage(
        channel="telegram", sender=str(ROOM), kind=MessageKind.GROUP_JOIN,
        conversation_id=str(ROOM),
        group_join=GroupJoin(members=(JoinedMember(user_id=str(ALICE), name="Alice"),)))


def test_the_join_carries_the_room_and_never_who_added_the_member():
    got = _on().parse_inbound(_chat_member())
    assert (got.sender, got.conversation_id) == (str(ROOM), str(ROOM))
    assert got.author == "" and got.raw == {} and got.message_id == ""
    assert str(ADDER) not in repr(got)


def test_the_display_name_folds_first_and_last_then_falls_back_to_username():
    with_last = _on().parse_inbound(_chat_member(user=_person(first="Alice", last_name="Silva")))
    assert with_last.group_join.members[0].name == "Alice Silva"
    only_handle = _on().parse_inbound(
        _chat_member(user={"id": ALICE, "is_bot": False, "username": "alice_x"}))
    assert only_handle.group_join.members[0].name == "alice_x"


@pytest.mark.parametrize("payload,why", [
    (_chat_member(new_status="administrator", old_status="member"), "promotion"),
    (_chat_member(new_status="member", old_status="member"), "re-delivery, already in"),
    (_chat_member(new_status="left", old_status="member"), "a leave"),
    (_chat_member(new_status="restricted", new_extra={"is_member": False},
                  old_status="member"), "restricted-out"),
    (_chat_member(user=_bot()), "this bot (my_chat_member's job)"),
    (_chat_member(user={"id": 8, "is_bot": True, "first_name": "OutroBot"}), "another bot"),
    (_chat_member(chat=_chat(chat_type="private")), "a 1:1 chat"),
    (_chat_member(chat=_chat(is_forum=True)), "a forum"),
    ({"chat_member": "not-an-object"}, "garbled"),
], ids=["promotion", "repeat", "leave", "restricted-out", "the-bot", "another-bot",
        "private", "forum", "garbled"])
def test_chat_member_shapes_that_are_not_a_join_drop(payload, why):
    assert _on().parse_inbound(payload) is None, why


# ── new_chat_members service message: one or many at once ───────────────────────────────────

def test_new_chat_members_naming_people_is_a_group_join_with_the_message_id():
    got = _on().parse_inbound(_service(new_chat_members=[_person(ALICE, "Alice")]))
    assert got == InboundMessage(
        channel="telegram", sender=str(ROOM), kind=MessageKind.GROUP_JOIN, message_id="9",
        conversation_id=str(ROOM),
        group_join=GroupJoin(members=(JoinedMember(user_id=str(ALICE), name="Alice"),)))


def test_several_people_added_at_once_are_one_event_in_order():
    got = _on().parse_inbound(_service(
        new_chat_members=[_person(ALICE, "Alice"), _person(BOB, "Bob")]))
    assert got.group_join.members == (
        JoinedMember(user_id=str(ALICE), name="Alice"),
        JoinedMember(user_id=str(BOB), name="Bob"))


def test_the_bot_among_a_batch_is_the_bots_own_membership_not_a_group_join():
    """A batch that adds the bot (alone or beside people) is the bot's OWN join — MEMBERSHIP —
    which ``_service_membership`` resolves first, so a GROUP_JOIN never also fires for it."""
    got = _on().parse_inbound(_service(new_chat_members=[_person(ALICE, "Alice"), _bot()]))
    assert got.kind is MessageKind.MEMBERSHIP and got.group_join is None


def test_a_batch_of_only_bots_is_not_a_group_join():
    other_bot = {"id": 8, "is_bot": True, "first_name": "OutroBot"}
    got = _on().parse_inbound(_service(new_chat_members=[other_bot]))
    assert got.kind is MessageKind.UNKNOWN and got.group_join is None


def test_a_service_join_in_a_forum_drops():
    assert _on().parse_inbound(
        _service(chat=_chat(is_forum=True), new_chat_members=[_person()])) is None


def test_a_member_leaving_never_becomes_a_join():
    got = _on().parse_inbound(_service(left_chat_member=_person()))
    assert got.kind is MessageKind.UNKNOWN and got.group_join is None


# ── the switch ──────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("payload", [
    _chat_member(), _service(new_chat_members=[_person()]),
], ids=["chat_member", "service"])
def test_with_the_switch_off_every_group_join_shape_drops(payload):
    assert _off().parse_inbound(payload) is None


def test_the_group_join_field_is_reserved_and_hidden_at_its_default():
    msg = InboundMessage(channel="telegram", sender="42")
    assert msg.group_join is None and "group_join" not in repr(msg)
    by_name = {f.name: f for f in dataclasses.fields(InboundMessage)}
    assert by_name["group_join"].kw_only
    joined = _on().parse_inbound(_chat_member())
    assert "group_join=GroupJoin(" in repr(joined)
