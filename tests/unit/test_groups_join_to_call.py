"""From the bot being put in a WhatsApp room to a member calling it, over the whole package.

The bot's own id is read ONCE, beside the registration, and never by a message; a read that fails leaves the
room registered and deaf to a mention, and never with an old id. Every name, id and number is invented."""

from __future__ import annotations

from types import SimpleNamespace

from cogno_gateway.groups.door import GroupDoor, triggered
from cogno_gateway.groups.registry import (Group, InMemoryGroupStore, invalidate_doors, read_bot_lid_and_subject,
                                           record_membership, record_room_from_message, wa_same_number)
from cogno_gateway.types import InboundMessage, Membership, MessageKind

T, ROOM = "tenant-a", "room-61" + "@g.us"
OWNER, AUTHOR = "5500930000001" + "@s.whatsapp.net", "5500930000002" + "@s.whatsapp.net"
MEMBERS = (("61@lid", AUTHOR), ("62@lid", OWNER))


class _Channel:
    def __init__(self):
        self.reads, self.answer = 0, ((OWNER,), MEMBERS)

    async def group_participants(self, room):
        self.reads += 1
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class _Host:
    """What an application does with the package, and nothing more."""

    def __init__(self):
        self.store, self.channel = InMemoryGroupStore(), _Channel()
        self.door = GroupDoor(self.store, flag=True, cache_s=30.0, recheck_s=1.0, clock=lambda: 0.0)

    async def join(self):
        msg = InboundMessage(channel="whatsapp", sender=ROOM, kind=MessageKind.MEMBERSHIP, conversation_id=ROOM,
                             membership=Membership("joined", "A name somebody typed"))
        done = await record_membership(self.store, T, msg, flag=True)
        read, _subject = await read_bot_lid_and_subject(self.channel, ROOM, same=wa_same_number)
        await self.store.record_bot_lid(T, ROOM, read.bot_lid)
        return done

    async def open(self):
        await self.store.update_policy(T, ROOM, {"enabled": True, "daily_budget_set": True, "trigger": "mention"})
        invalidate_doors(T)

    async def says(self, *mentioned):
        group = await self.door.room(T, ROOM)
        msg = InboundMessage(channel="whatsapp", sender=ROOM, text="hello", conversation_id=ROOM, author=AUTHOR,
                             mentioned_ids=mentioned)
        return group is not None and triggered(group, msg)

    async def row(self):
        [row] = await self.store.list_groups(T)
        return SimpleNamespace(lid=row.bot_lid, enabled=row.enabled, name=row.name)


async def test_a_room_is_silent_until_it_is_opened_and_then_a_mention_calls():
    host = _Host()
    assert await host.join() == "registered"
    row = await host.row()
    assert (row.lid, row.enabled, row.name) == ("62@lid", False, "")
    assert await host.says("62@lid") is False                           # nobody opened the room
    await host.open()
    assert await host.says("62@lid") is True
    assert await host.says("61@lid") is False and await host.says() is False
    assert host.channel.reads == 1                                      # one per registration, none per message


async def test_a_failed_read_leaves_the_room_deaf_and_a_new_one_replaces_the_old_id():
    host = _Host()
    host.channel.answer = RuntimeError("down")
    await host.join()
    await host.open()
    assert (await host.row()).lid == "" and await host.says("62@lid") is False
    host.channel.answer = ((OWNER,), (("61@lid", AUTHOR), ("69@lid", OWNER)))
    assert await host.join() == "present_again"
    assert (await host.row()).lid == "69@lid"
    assert await host.says("69@lid") is True and await host.says("62@lid") is False
    host.channel.answer = RuntimeError("down")
    await host.join()
    assert (await host.row()).lid == "" and host.channel.reads == 3


async def test_a_room_that_registers_or_leaves_makes_the_doors_read_the_store_again():
    store = InMemoryGroupStore()
    store.put_policy(Group(T, ROOM, enabled=True, daily_budget_set=True))
    door = GroupDoor(store, flag=True, cache_s=1e6, clock=lambda: 0.0)
    assert await door.room(T, ROOM) is not None
    left = InboundMessage(channel="telegram", sender=ROOM, kind=MessageKind.MEMBERSHIP, conversation_id=ROOM,
                          membership=Membership("left", ""))
    assert await record_membership(store, T, left, flag=True) == "left"
    assert await door.room(T, ROOM) is None                             # shut at the next message
    first = InboundMessage(channel="whatsapp", sender="room-62", conversation_id="room-62", text="hello")
    assert door.known(T, "room-62") is False
    assert await record_room_from_message(store, T, first, flag=True) == "registered"
    assert await door.known_fresh(T, "room-62") is True
