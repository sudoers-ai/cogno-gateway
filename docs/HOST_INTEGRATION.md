# Host Integration Guide

How to wire `cogno-gateway` into a real application. The library ships the
**channel transport** (verify · parse · fetch media · send); the host owns the
**HTTP endpoint, the per-tenant config, and the orchestration**. Companion to
`examples/host_min.py`.

> TL;DR — on a webhook: `channel.verify(...)` → `channel.parse_inbound(payload)` →
> (if audio, `channel.fetch_media(...)` → cogno-vox STT) → run the pipeline →
> (cogno-vox TTS) → `channel.send(sender, OutboundMessage(...))`.

---

## 1. The boundary

| Concern | Owner |
| --- | --- |
| Verify signature, parse provider payload, fetch media, send, chunk outbound | **gateway** |
| Outbound **markup** — markdown bold into the channel's own dialect | **gateway** |
| Reading an exported WhatsApp conversation (`cogno_gateway.whatsapp_export`) | **gateway** |
| Who an exported name is, and which of its messages are kept | **host** |
| What is kept of a member's reaction (`turn_reactions`) and of a poll and its votes (`polls`) | **gateway** (the contract and an in-memory double) |
| Which of a poll's options a Telegram index names, and who may see who voted | **host** |
| The photo a member dropped in a room just before calling the bot (`media_carry`) | **gateway** keeps it for a moment, in memory; the **host** says which message called |
| Which address of this deployment is live now, and whether it answers (`public_url`) | **gateway** |
| The ports, the variables and the tunnel names that address is found by; the alarm when it is down | **host** |
| One pass that points every Telegram bot back at the live address (`telegram_webhook_sweep`) | **gateway** |
| Where the channels are kept, and the schedule of that pass | **host** |
| Is an address somebody typed a public one, at the save and at every call (`outbound_address`) | **gateway** |
| Who is held to that rule, and the mark on the stored row | **host** |
| The key in a webhook's path, the live channel it opens, the key of a conversation, the wait that joins a burst (`ingress`) | **gateway** |
| Where the channels and the contacts are kept, the numbers of that wait, the record of a message whose sender is ambiguous | **host** |
| The lines, the bot's own message ids, the pause and the longer history of a group room, and what a purge of them reaches (`rooms`) | **gateway** |
| Every limit and retention of a room, the table of the longer history, the words of a pause, what happens to a message deleted in the chat | **host** |
| Which rooms a tenant has, which are open, who may call the bot in one, and the room's daily cap (`groups`) | **gateway** (the rules, a store contract and an in-memory double) |
| Who an author IS (registered, enabled, identified), the plan, the tenant's own settings, and what a silence is logged as | **host** |
| The table of rooms, the ledger of what each session cost, and the lock a room's turns run under | **host** |
| A notice to somebody who did not just write, what became of it, a conversation passed to a person and back, the pause while the team answers (`relay`) | **gateway** |
| Who receives it, the words, the stores and the timers of that, and the moment each message arrived | **host** |
| Outbound **structure** — which fields, which order, which grouping | **host** / its tools |
| The HTTP endpoint (FastAPI/Flask/…), routing, background tasks | **host** |
| Per-tenant channel creds (bot token / Evolution apikey+instance / secret) | **host** |
| Running cognition; STT/TTS (cogno-vox); feedback policy | **host** |

The gateway imports neither `cogno-anima` nor `cogno-vox` — it's pure transport,
a sibling of vox. The host connects them.

---

## 2. Receiving (inbound)

```python
from cogno_gateway import create_channel, ChannelConfig, MessageKind

channel = create_channel("telegram", ChannelConfig(token=bot_token, secret=hook_secret))

# inside your webhook handler:
if not channel.verify(headers=request.headers, body=raw_body):
    return 401
msg = channel.parse_inbound(await request.json())

# ── Verification default (three states) ──
# `ChannelConfig.require_secret` defaults to `None` (unset) = the kind's SECURE DEFAULT:
#   * a PROVIDER webhook (Telegram / Evolution / WhatsApp Cloud) FAILS CLOSED — `verify()`
#     rejects an inbound delivery when no secret is configured, since anyone who learns the URL
#     could forge one;
#   * the WEB widget stays OPEN — it is the host's OWN auth/CORS-guarded chat route, with no
#     third party to share a secret with, so failing it closed would break the web chat for no
#     gain.
# An explicit `True`/`False` is HONOURED BY EVERY KIND: a deployment with no secret opts out with
# `ChannelConfig(..., require_secret=False)`; a host that wants the web widget verified sets
# `require_secret=True` on it. Only the literal `False` waives the check: an empty text or a `0` read
# from a settings file keeps it closed. The verify() refusal line says how to opt out and never logs
# the secret. (Internally the posture is read via `ChannelConfig.secret_required(default=...)`.)
if msg is None:
    return 200                                  # echo / unsupported event — ignore

if msg.kind == MessageKind.AUDIO:
    audio = await channel.fetch_media(msg.media)   # → bytes → cogno-vox STT → text
elif msg.kind == MessageKind.REACTION:
    handle_feedback(msg.reaction.emoji, msg.reaction.target_message_id)   # host policy
else:
    text = msg.text
```

`InboundMessage` is content-typed (`MessageKind`): `TEXT`, `IMAGE`, `AUDIO`,
`VIDEO`, `DOCUMENT`, `LOCATION`, `REACTION`, `STICKER`, `INTERACTIVE`. Media is a
`MediaRef` (provider file id / URL) you resolve lazily with `fetch_media`;
reactions carry `emoji` + `target_message_id`; replies carry `reply_to`. A tapped
quick-reply / list option / inline button arrives as `kind=INTERACTIVE` with
`selection: ButtonReply(id, title)` — the `id` is the payload you sent.
On Telegram, a video, a round video message (`video_note`) and a GIF (`animation`) all arrive
as `VIDEO` (since 0.1.20); a host that cannot watch video still sees one and can say so.

**Group chats: dropped unless you opt in, and only on Telegram.** By default a message you
receive is a 1:1 message: the Telegram adapter drops `group`/`supergroup` chats (message, button
tap and reaction), the Evolution adapter drops `@g.us` (message and presence), and the WhatsApp
Cloud adapter drops a message whose object carries a `group_id` (every kind; since 0.1.2).
`InboundMessage` carries seven group fields, keyword-only and at the value that IS the 1:1 case:

| field | default | means |
|---|---|---|
| `conversation_id` | `""` | where a reply goes (the group); `""` = reply to `sender`, as today |
| `author` | `""` | the member who wrote it; `""` = the sender wrote it |
| `mentions_bot` | `False` | the text @-mentions this bot (meaningful only in a group) |
| `reply_to_bot` | `False` | it replies to one of this bot's messages (only in a group) |
| `reply_to_message_id` | `""` | the provider id this message QUOTES (Evolution `data.contextInfo.stanzaId`, Telegram `reply_to_message.message_id`), exposed so a host can decide `reply_to_bot` itself (since 0.1.9) |
| `mentioned_ids` | `()` | the LIDs this message @-mentions (Evolution `data.contextInfo.mentionedJid`), exposed so a host can decide `mentions_bot` against the bot's own LID (since 0.1.10); on Telegram, the ids of the OTHER people a `text_mention` marks |
| `author_is_bot` | `False` | the author is a bot |
| `membership` | `None` | set only on a `MessageKind.MEMBERSHIP` message: THIS bot joined or left the room (0.1.6) |

They stay out of `repr` while at their default; `dataclasses.asdict` does carry them (a dataclass
field cannot leave it). `dataclasses.replace` carries them through, so normalising `sender` never
loses the group.

**Telegram fills them when you opt in (since 0.1.4).** Build the adapter with
`ChannelConfig(accept_groups=True, bot_username="@your_bot")` (the handle from `getMe`, with or
without the `@`, any case). The default, `False`, is 0.1.3 byte for byte. With it on, a group
`message` arrives with:

| field | value in a group |
|---|---|
| `sender` | the ROOM's `chat.id` (negative) — **not the member** |
| `conversation_id` | the same room id |
| `author` | the member's `from.id` (in a private chat with the bot, that is their `chat.id`) |
| `author_is_bot` | `from.is_bot` — Telegram can deliver another bot's messages to a bot with privacy mode off |
| `mentions_bot` | an entity calls THIS bot: `mention` `@your_bot`, `text_mention` of the bot's user, or `bot_command` `/cmd@your_bot`, read from `entities` or `caption_entities`. Offsets are UTF-16 code units. The text alone is never read. No `bot_username` → never |
| `reply_to_bot` | `reply_to_message.from` is this bot: by the id in the token's prefix, or, when the token has none, by the handle on a user marked `is_bot` |
| `reply_to_message_id` | `reply_to_message.message_id`, whoever wrote that message; `""` when it answers none |
| `mentioned_ids` | the user ids of the `text_mention` entities, without this bot's: members with no `@username`, whose mention shows no `@` in the text. A `mention` by `@username` carries no id and is only in the text |

`sender` is the room on purpose: Telegram numbers messages per chat, so deduplicating on
`(sender, message_id)` stays correct, and a reply sent to `sender` goes to the room. Resolve the
person from `author`. Still dropped with the switch on: a group button tap or reaction, a message
posted on behalf of a chat (`sender_chat`: an anonymous admin, a linked channel's post), a message
with no `from`, and a forum supergroup (`is_forum`). **What reaches a turn is yours to decide**:
which rooms are registered, which trigger counts, who may speak. The adapter only parses.

**The bot joined or left a room (Telegram, since 0.1.6, with the same switch on).** A message of
kind `MessageKind.MEMBERSHIP` says it: `sender` and `conversation_id` are the room, `author` is
empty (who added the bot is not carried), and `membership` is a `Membership(status, title)` whose
`status` is `MEMBERSHIP_JOINED` or `MEMBERSHIP_LEFT` (the provider's `member`, `administrator`,
`restricted`, `left` and `kicked` are folded at parse) and whose `title` is the room's name (`""`
when absent; it is the room's text, never a log value). Two shapes produce it:

| shape | joined | left |
|---|---|---|
| `my_chat_member` (the bot's own status changed) | `member`, `administrator`, `restricted` with `is_member` | `left`, `kicked`, `restricted` without it |
| service message (every bot receives these, whatever its privacy mode) | `new_chat_members` naming the bot; `group_chat_created`; `migrate_from_chat_id` (a group upgraded to a supergroup gets a NEW id: this is the new room) | `left_chat_member` naming the bot; `migrate_to_chat_id` (the old room) |

A REMOVAL arrives only as `my_chat_member`: a kicked bot receives nothing more from that room.
`TelegramWebhookRegistrar` subscribes to it since 0.1.6, but a bot registered before keeps its old
subscription until its webhook is registered again (`setWebhook` replaces the record); until then
it still sees a join. Both shapes can arrive for the same join, so a host must handle a repeat.
Dropped: the switch off, a private chat or a channel, a forum supergroup, a member that is not
this bot. A service message about somebody ELSE joining is now a `GROUP_JOIN` (below); one about
somebody else leaving still parses as before, kind `UNKNOWN`.

**Members OTHER than this bot joined a room (since 0.1.28, Telegram and WhatsApp, same switch
on).** A message of kind `MessageKind.GROUP_JOIN` says it: `sender` and `conversation_id` are the
room, `author` is empty (who added them is not carried), and `group_join` is a `GroupJoin` whose
`members` is a non-empty tuple of `JoinedMember(user_id, name)` in the order the provider listed
them (a batch add is ONE event). `user_id` is the member's id at the provider — the same value a
channel's `author` carries — and `name` is their DISPLAY name when the provider delivers it, the
one piece of third-party text the event holds, offered only so a host MAY greet by name; never a
log value, never a route. Only JOINS: a member leaving, a promotion or a demotion never becomes
one. What goes to log is the host's to decide; keep it to a count and the kind.

| channel | shapes that produce a join | the bot's own arrival |
|---|---|---|
| Telegram | a `chat_member` transition from absent (`left`/`kicked`/`restricted` without `is_member`) INTO the room — the one shape for an INVITE-LINK join, delivered only to an ADMIN bot once the webhook subscribes to `chat_member` (since 0.1.28); and a `new_chat_members` service message naming people | excluded by its known id/handle — it is a `MEMBERSHIP`, never a `GROUP_JOIN` (`name` carries `first_name`+`last_name`, else the `@username`) |
| WhatsApp (Evolution) | `group-participants.update` with `action == "add"`; subscribe `GROUP_PARTICIPANTS_UPDATE` on the webhook (since 0.1.28). A participant is a bare JID string or an object (`{"id": "<lid>@lid", "phoneNumber": "<phone>@s.whatsapp.net", …}`); an object surfaces the first of `phoneNumber`/`id` that is a phone JID — a `@lid`-only object drops. `name` is always `""` — the event carries no display name | NOT excludable by the pure parser (it cannot know its own JID, the same limit as `mentions_bot`): every added member is surfaced by their PHONE JID and the HOST drops its own id by comparing it with its own phone number, NOT the `@lid` |

`chat_member` and `new_chat_members` can BOTH fire for the same Telegram add, so a host must
handle a repeat — the service message carries a `message_id` (deduplicable), the `chat_member`
and the WhatsApp event carry none (dedup them by `(room, member, day)` as your welcome needs).
A re-delivered `chat_member` whose old and new status are both "in" is not a join and never
becomes a second one.

**Can the bot read the room? (BotFather's privacy mode, since 0.1.6.)** With privacy mode ON,
Telegram delivers to a bot in a group ONLY the commands addressed to it (`/x@your_bot`), the
replies to its own messages and the service messages: an @mention alone never arrives. Ask with
`TelegramChannel.reads_all_group_messages()` or `TelegramWebhookRegistrar.reads_all_group_messages(
token=…)` — `getMe`'s `can_read_all_group_messages`: `False` = privacy ON, `True` = off, `None` =
unknown (a failed or partial answer), never a guess. The fix is the bot owner's: BotFather →
`/mybots` → the bot → Bot Settings → Group Privacy → Turn off.
**WhatsApp Cloud marks a group only inside the message.** Meta delivers a reply in a group the
business created through its Groups API under the same `messages` webhook field as a 1:1 message,
with a `group_id` in the message object and `from` set to the participant. Until 0.1.2 the adapter
did not read it, so such a reply arrived as a 1:1 message of the participant and the answer went
to them in private; it is now dropped in `parse_batch`, and the 1:1 messages of the same delivery
still arrive. A `group_id` that names no group — absent, `null`, empty or blank — is read as a
1:1 message, exactly as before. **Inert for a host until it moves its pin of this library.**

**Evolution fills the group fields when you opt in (since 0.1.9), with `accept_groups=True`.** The
default, `False`, is byte for byte the old drop of every `@g.us`. With it on, a group `message`
arrives with:

| field | value in a group |
|---|---|
| `sender` / `conversation_id` | the ROOM's `key.remoteJid` (`…@g.us`) — the two are equal, so a host can never read a group as a 1:1 |
| `author` | `key.participantAlt` — the member's PHONE JID (`<phone>@s.whatsapp.net`). `key.participant` is always the member's `<lid>@lid`, which does NOT route, so it is never the author |
| `author_is_bot` | `False` (WhatsApp has no `is_bot`) |
| `reply_to_message_id` | `data.contextInfo.stanzaId` — the id of the message this one quotes (a top-level sibling of `message`, null on a plain message), exposed so a host can decide `reply_to_bot` against its own record of what it sent |
| `mentioned_ids` | `data.contextInfo.mentionedJid` — the LIDs (`<digits>@lid`) the message @-mentions, verbatim (since 0.1.10), exposed so a host can decide `mentions_bot` against the bot's own LID |

The author comes ONLY from a phone JID: **a group message with no `key.participantAlt`, or one that
is not a `@s.whatsapp.net` JID, is dropped** (there is no `@lid`→phone bridge to route it). `key.
fromMe` still drops here — it is NOT the bot's own echo (Evolution links Baileys with
`emitOwnEvents: false`, so an API send never returns as an event), but a message this account sent
from another device, read by the sibling `parse_own_message` (since 0.1.25). `mentions_bot` is NOT
set by the parser: a WhatsApp
@mention names the bot by its own `@lid`, which the pure parser does not know, so it only EXPOSES
the mentioned LIDs in `mentioned_ids` and the HOST decides the mention. **`reply_to_bot` is yours to
decide from `reply_to_message_id`**: the parser is pure and does not know which ids are the bot's own
— a host that keeps a short record of the ids it sent to a room (as the Cogno host does, in its room
buffer) reads a reply to one of them as a call to the bot.

To learn the bot's own LID for `mentions_bot`, call **`await channel.group_participants(group_jid)`**
beside a room's registration (never on a turn): it returns `(owner_jids, members)` — the `ownerJid`
of every `fetchInstances` item whose `name == instance` (a tuple) and the room's `(id, phoneNumber)`
members from `GET /group/findGroupInfos` (one flat object; its `subject`, the room's name, is never
read or logged). Apply «exactly one, or nothing»: with exactly one owner candidate, the bot's LID is the
`id` of the one member whose `phoneNumber` matches it; 0 or more than one owner, or 0 or more than
one matching member, is ambiguous — store nothing. A message whose `mentioned_ids` contains the
stored LID called the bot. Any read failure yields `((), ())` — store no LID and a mention cannot
fire (never a guessed LID). The `fetchInstances` item's `token` and `number` are never read,
returned or logged.

---

## 3. Replying (outbound)

```python
from cogno_gateway import OutboundMessage, MediaRef

async def deliver(channel, to, message) -> bool:
    """`send` RETURNS a failure, it does not raise one: a reply whose `ok` nobody reads is lost in
    silence. What to do about it (retry, tell somebody, keep it for later) is the host's."""
    sent = await channel.send(to, message)
    if not sent.ok:
        log.warning("reply not delivered: %s", sent.error)      # never holds the credential
    return sent.ok

await deliver(channel, msg.sender, OutboundMessage(text=reply_text))            # text (auto-chunked)
await deliver(channel, msg.sender, OutboundMessage(audio=tts_bytes,             # voice note (vox TTS)
                                                   audio_format="opus"))
await deliver(channel, msg.sender, OutboundMessage(media=[MediaRef(url="https://…/file.pdf",   # document
                                                                   mime="application/pdf",
                                                                   filename="report.pdf",
                                                                   caption="The report")]))
await deliver(channel, msg.sender, OutboundMessage(media=[MediaRef(url="https://…/chart.png",  # visible image
                                                                   mime="image/png")]))
await deliver(channel, msg.sender, OutboundMessage(reaction=Reaction("👍", msg.message_id)))
await deliver(channel, msg.conversation_id,                                     # react in a GROUP
    OutboundMessage(reaction=Reaction("👍", msg.message_id,
                                      author=msg.author_raw or msg.author)))

from cogno_gateway import Button                                                # quick-reply buttons
await deliver(channel, msg.sender, OutboundMessage(text="Confirmar agendamento?",
    buttons=[Button("confirm", "Sim ✅"), Button("cancel", "Não ❌")]))
```

The examples below send through the same `deliver`.

A `MediaRef` whose `mime` is in `cogno_gateway.IMAGE_MIMES` (`image/jpeg`, `image/png`) is sent as
a **visible image** on every channel (Telegram `sendPhoto`, WhatsApp `sendMedia` with
`mediatype: image`, Cloud API `type: image`); any other MIME — WebP included — or none goes as a
document attachment.

**An animation.** An `AnimationRef` in `media` is an item that plays without a tap, from its bytes (`data`)
or its address (`url`):

| Channel | How it goes | Bytes | Address | Caption |
| --- | --- | --- | --- | --- |
| WhatsApp (Evolution) | animated sticker (`sendSticker`) | animated WebP | `.gif`, `.webp` | none |
| Telegram | `sendAnimation` | GIF, MP4 | `.gif`, `.mp4` | yes |
| WhatsApp Cloud API, web | refused | | | |

Anything outside the table is refused before any call, the message's text included, with
`error="animation_unsupported"`, so the host can send something else in its place. The two channels
share no byte format: keep both, or convert. WhatsApp clients are known to want a sticker square
(512×512) and up to 500 KB; the adapter does not measure it, and the server accepts a larger one
without saying the client will not play it.

**A document's name and caption.** Set `MediaRef.filename`: the Evolution adapter sends it as
`fileName`, which is what the recipient sees and what the server derives the file's type from. It
is cleaned on the way out (last path segment only, no control characters, at most 120 characters with
the extension kept). Left empty, the adapter sends a default for the MIME (`documento.pdf`, `documento.xlsx`, …;
`documento.bin` when neither the MIME nor the URL says what it is), and a name with no extension gets
the one of its MIME. Telegram takes no name for a document sent by URL, and the Cloud adapter does
not send one. `caption` goes with the document on all three. Inbound, `media.filename` is the name
the person's document arrived with — their text, so never a log value or a path as it stands.

**Reacting in a group (0.1.26).** A 1:1 reaction needs only `emoji` + `target_message_id`. A
**group** reaction needs the author of the message being reacted to: pass it as `Reaction.author`,
and the Evolution adapter adds it to the `sendReaction` key as `participant` (Telegram's reaction
ignores it — a chat id is enough there). Send it to the room (`msg.conversation_id`), not the
member. The value to pass is **`msg.author_raw`** — the raw `key.participant` exactly as the
message arrived (usually `<lid>@lid`), because a reaction key must repeat the original message's
key as it came — with `msg.author` (the phone JID from `key.participantAlt`) as a fallback when the
raw one is absent. `author_raw` is for reacting/quoting only, never an identity and never a log
value. `author=""` sends no `participant`, so a 1:1 reaction is byte-for-byte the request of
before.

**The "typing…" indicator (`send_typing`).** While a turn runs, show the contact that a reply is
coming:

```python
sent = await channel.send_typing(msg.sender)   # True = a provider call was made; False = no-op
```

It is best-effort and ephemeral (the outbound twin of inbound `parse_presence`): one provider
call, no retry, a short timeout, and it never raises — a transport failure is swallowed and
reported as `False`, the same value a channel with no typing surface returns without a call. The
provider expires the indicator a few seconds after the call, so to keep it up for the length of a
turn a host **loops** it (a ~4s keepalive) and stops when the reply is sent. `TelegramChannel`
(`sendChatAction`, `typing`) and `EvolutionChannel` (`/chat/sendPresence`, `composing`) return
`True`; `WhatsAppCloudChannel` and `WebChannel` are no-ops returning `False`, which is the signal
the keepalive reads to stop looping. Pass `recording=True` for the "recording audio" variant
(Telegram `record_voice`, Evolution `recording`) when the reply will be a voice note. Because a
host may pin a gateway version without this method yet, probe for it —
`getattr(channel, "send_typing", None)` — before calling.

**Answering in a group (Telegram, 0.1.4):** send to `msg.sender` (the room) and set
`reply_to_message_id=msg.message_id`. The first text chunk is threaded to that message
(`reply_parameters`, with `allow_sending_without_reply`, so a deleted original never costs the
reply), and the rest go out as before. A value that is not a positive integer is ignored, and
the other adapters ignore the field. A button tapped in a group is dropped at parse, so a group
reply should carry none.

**@-mentioning members in a group (WhatsApp, 0.1.17).** List the members in
`OutboundMessage(mentions=[Mention(user_id, label)])` and compose the `text` with each one's
`channel.mention_token(user_id, label)` — the host writes the token, never a bare `@`:

```python
from cogno_gateway import Mention
tok = wa.mention_token(author_jid, "Ana")                       # "@5511999999999" on WhatsApp
await deliver(wa, room_jid, OutboundMessage(text=f"{tok} done ✅", mentions=[Mention(author_jid, "Ana")]))
```

`Channel.mention_token` is the **single definition** of how a mention appears in a channel's text,
so the rule lives in one place and the host never hard-codes an `@`:

| channel | `mention_token(user_id, label)` | sends a notification? |
|---|---|---|
| `EvolutionChannel` (WhatsApp) | `"@" + <id digits>` for a mentionable id; the plain `label` for a LID | yes, via `sendText` `mentioned` |
| `TelegramChannel` | the plain `label` | yes, via a `text_mention` entity over the token |
| `WhatsAppCloudChannel` | the plain `label` (the Cloud API has no groups) | no |
| `WebChannel` | the plain `label` | no |

On **WhatsApp**, `EvolutionChannel.send` adds `"mentioned": [<the ids>]` to the `sendText` body, and
**only on the chunk whose text holds the tokens**; it never sends `mentionsEveryOne`. WhatsApp shows
each member the contact's own name in place of the `@` token. The limits and edges:

- **At most `MAX_MENTIONS` (3)** on one message. More raises `ValueError` **before any HTTP** — the
  host is expected never to compose more, so this is the net, not a path to handle.
- **A LID (`<digits>@lid`) is never mentioned.** This Evolution/Baileys version does not reliably
  carry a LID through an outbound mention, so a LID `user_id` yields the plain `label` (no `@`) and is
  left out of `mentioned`. Mention a member by the **phone JID** the parser exposes as a group
  message's `author` (`key.participantAlt`), which is the id WhatsApp mentions them by.
- **A token the host forgot** — a mentionable id whose `@`-token is not in the `text` — is dropped
  from `mentioned` (it would notify nobody) and logged `event=mention_token_absent`, with no id.

On **Telegram** (0.1.18), `TelegramChannel.send` notifies the member with a `text_mention` entity on
`sendMessage` instead of a `mentioned` array. The entity spans the member's token (the plain `label`)
and carries their numeric `user.id`, so a member with no public `@username` is still pinged. The
`offset` and `length` are in **UTF-16 code units** — an emoji before or inside a name is a surrogate
pair and counts as two — and the entity rides only on the chunk whose text holds the token. The
gateway sets no `parse_mode`, so the entities are the only parse surface and the body is sent
literally. The same `MAX_MENTIONS` ceiling (raising `ValueError` before any HTTP) and
`event=mention_token_absent` warning (no id) apply; a `user_id` that is not a Telegram numeric id
yields no entity.

The **WhatsApp Cloud API** (no groups) and the **web widget** ignore `mentions`, send the text
unchanged, and log `event=mentions_unsupported` (no id).

Buttons render natively per channel — Telegram inline keyboard, WhatsApp Cloud
interactive buttons, Evolution `sendButtons`. The user's tap comes back as an
`INTERACTIVE` inbound carrying `selection.id` (`"confirm"` / `"cancel"`).

**More than 3 options?** Quick-reply buttons cap at 3 on WhatsApp; use a **list
menu** (up to ~10 rows). Same tap-back contract (`INTERACTIVE` + `selection.id`):

```python
from cogno_gateway import ListMenu, ListSection, Button
await deliver(channel, msg.sender, OutboundMessage(text="Escolha um serviço:",
    list_menu=ListMenu(button="Ver serviços", sections=[ListSection("Serviços", [
        Button("corte", "Corte"), Button("barba", "Barba"),
        Button("mani", "Manicure"), Button("massa", "Massagem")])])))
```

→ a WhatsApp list message / a Telegram inline keyboard (one row per option).

`send` chunks long text (`split_message`, default 600 chars / 6 chunks — override
via `ChannelConfig.max_chars`) and returns a `SendResult(ok, message_ids, error)`.
A transport failure is returned (`ok=False`), not raised, so the host decides.
`error` is the status and the exception's class (`502 HTTPStatusError`, `ReadTimeout`), never the
exception's text, which may quote the request and its credential. On Telegram it is the provider's own
wording, with the bot token masked. `fetch_media` RAISES instead: httpx's own classes, with
`exc.response.status_code` where there was an answer that was read, and the same short message.

**A credential no request can carry is `credential_invalid`, and nothing is sent.** Before there is a
request, `cogno_gateway.credential` reads the channel's: a header takes printable ASCII with no space at
either end (Evolution, the Cloud API), a URL takes the characters it writes unchanged (Telegram). A line
break or a typographic quote pasted with the key is the usual case. `send` returns it as `error`,
`send_typing` answers `False`, and `fetch_media` and the provisioner raise `CredentialError`, an
`httpx.LocalProtocolError`. A host can ask the same question when the credential is SAVED, which is when
somebody is there to correct it: `header_credential(key)` or `path_credential(token)`, which raise it.

**Pacing a long PRIVATE reply's chunks (`ChunkPacing`, 0.1.27).** By default a reply's chunks all
leave at once. A host can ask for a short human pause BETWEEN chunks, with the "typing…" indicator
up during it, so a multi-part reply reads as if it were being written rather than pasted:

```python
from cogno_gateway import ChannelConfig, ChunkPacing
cfg = ChannelConfig(token=..., chunk_pacing=ChunkPacing(enabled=True))   # min 2s / max 3s / budget 10s
```

The first chunk leaves immediately; each later chunk is preceded by a pause in
`[min_seconds, max_seconds]` scaled by that chunk's size, and the pauses are bounded — their sum
never exceeds `total_budget_seconds`, so pacing can never add more than the budget to a turn. It is
**OFF by default** (byte-for-byte the old behaviour) and applies to **PRIVATE conversations only** —
a group send is never paced (the channel reads "group" from the recipient). Only the channels that
can show typing honour it (`TelegramChannel`, `EvolutionChannel`); `WhatsAppCloudChannel` and
`WebChannel` are unaffected. A single message opts out with `OutboundMessage(pace=False)` so it
leaves all at once even when pacing is on — the host's per-message control of "conversation vs.
alert" (a notification, a reminder, a one-time code). Polls, button menus and list menus are not
paced.

**Send retries (write-safe only).** The Evolution and WhatsApp Cloud adapters retry a send a few
times (0.5 s → 1 s → 2 s backoff, 3 attempts total) but ONLY where the request provably never
reached the provider — a connection failure, a 429 (a short `Retry-After` honoured; a long one is
returned as a failure rather than hung on), or a 502/503/504. A **read timeout** is never retried:
it could duplicate a message the provider already accepted, which on a billed/template channel is
the costly harm. Telegram keeps its own, deliberate read-timeout retry — on a conversational
channel a duplicate beats a silently lost reply.

### Markup: send markdown, get the channel's dialect

**Write `**bold**` and stop thinking about it.** Every adapter converts markdown bold into its
own channel's dialect on the way out — `*bold*` on WhatsApp, stripped on Telegram and on web —
via `to_channel_markup`, which is exported if you ever need it directly.

**Tables, on WhatsApp, Telegram and web (0.1.7).** None of them renders a markdown table (the web
widget has no markdown renderer — the reason its bold strips), so a reply that carried one reached
the contact as raw pipes and dashes. Those adapters now send it as a list
(`tables_to_lists`): the header's cells joined by « — » on the first line, then one
`• a — b — c` line per row; the delimiter row and empty cells are dropped, a `**bold**` cell is
still converted. The header is ONE first line rather than a prefix on every row: with three or
four columns a prefix repeats the column names on each line. A table is GFM's — a piped header
row with a delimiter row of as many cells right under it — so a line with a pipe in a sentence,
a block of piped lines without that row, and anything inside a fenced code block are left as
written, and text with no table is the same string. `markdown` and `plain` keep the table; the
day the web widget renders markdown, `web` leaves the set together with its bold cell.

Telegram and web strip because neither renders markup **today**: this gateway sets no Telegram
`parse_mode`, and the web widget draws the bubble as `whitespace-pre-wrap` with no markdown
renderer behind it (measured, not assumed). Both cells carry that condition in the table, so
they can be turned by whoever changes the surface.

This is the gateway's job and not yours for one reason: **it is the only layer that knows the
channel.** A tool has no channel in its call context, and the layer that writes the final reply
(the voicer) rewrites the marker anyway — measured on a live trace, an executor draft carrying
one asterisk was delivered carrying two, with every other byte identical. So a formatting
decision taken anywhere upstream is a suggestion; taken here it is the last word.

It is a delimiter swap, not a markdown renderer: only a paired `**` run is touched, by
CommonMark's own flanking rule, on one line. `2 * 3 * 4`, `2 ** 3 ** 4`, a glob, a bullet and an
unpaired `**` all reach the contact exactly as written. It runs before `split_message`, so a
bold run split across chunks is converted while its pair is still intact, and it is idempotent —
calling it twice changes nothing.

> **What this does NOT promise.** That the contact's app renders the result as bold. That is
> third-party behaviour and can only be established by sending to a real device. What is pinned
> here is that the payload leaves with the channel's documented marker.

#### The conversion leaves a record you can join against

Every adapter that sends emits one INFO line right after converting:

```
channel=whatsapp       event=outbound_markup chars_in=544 chars_out=540
channel=whatsapp_cloud event=outbound_markup chars_in=544 chars_out=540
channel=telegram       event=outbound_markup chars_in=544 chars_out=536
channel=web            event=outbound_markup chars_in=544 chars_out=536
```

It exists because nothing else in the stack can answer "what did the contact actually get?":
you persist the reply *before* handing it to `send`, and the conversion happens *inside* it, so
every stored number is pre-adapter. **`chars_in` is the figure you already log yourself** on the
line above your `channel.send(...)` — join the two and the pre/post pair closes; a mismatch says
something changed the text between your door and the adapter.

Three properties worth knowing before you wire dashboards to it:

- **Lengths, never the text.** The outbound reply is the contact's own data. Nothing here will
  ever carry it, so this line needs no redaction path and no purge path.
- **One line per outbound message, not per chunk** — the conversion runs before `split_message`.
  A 1558-character reply split into three chunks still logs once.
- **Emitted even when nothing changed.** A reply with no bold pair gives `chars_in ==
  chars_out`; that is a real message with no markup in it. The *absence* of the line means the
  conversion did not run — which is the distinction the record exists to draw. (No channel is on
  the identity cell: WhatsApp swaps the marker, Telegram and web strip it.)

It is INFO on purpose, which is a declared exception to this library's own "INFO is not
per-request" rule — see `LOGGING.md`. At DEBUG it would sit behind a switch that is off in
production, and a record nobody can read in production is not a record.

> **On Telegram the host does not decide about the FIRST transport failure — the channel
> already retried it once.** `TelegramChannel` pauses 0.5 s and repeats the one HTTP call that
> failed, and only a second failure becomes the `ok=False` you see. So a `SendResult(ok=True)`
> from this channel can be the second attempt, and **Telegram delivery is at-least-once**: the
> Bot API has no idempotency key, no client-supplied message id and no cheap read-back, so after
> a read timeout "it never arrived" and "it arrived and the answer was lost" are genuinely
> indistinguishable. The trade is deliberate and is written out in `TelegramChannel._post` — a
> duplicate reply is understood in a second, a silently lost one is never noticed, because the
> contact's own message showed as delivered on their side and they have no reason to repeat it.
>
> Two bounds worth knowing as an integrator. The retry is per **HTTP call**, not per `send()`,
> so on a chunked reply the maybe-duplicate is confined to one chunk rather than re-delivering
> every chunk that already succeeded. And it turns on `httpx.TransportError` only — no HTTP
> response ever existed — so no status code is ever retried: a 4xx and a 5xx both mean the
> server answered, and an answer repeated is the same answer. So does an answer that began and was
> cut on the way (`AnswerReadError`, below): the provider has the message.
>
> **The other channels do not do this**, and that asymmetry is not yet expressed in the `Channel`
> port: `cloud`, `evolution` and `web` still surface the first transport failure to you. A host
> that treats every channel as at-most-once is wrong about Telegram; one that assumes
> at-least-once everywhere will under-deliver on the rest. `message_ids` is best-effort for the
> same reason — when a call times out and its retry succeeds, the id recorded is the retry's.

> **`ChannelConfig.timeout` is now the READ budget, not the whole call.** It used to be handed
> to httpx as one number covering connect, read, write and pool alike, so a host that raised it
> to give a slow provider room was also giving a dead address that much time to fail in. The
> connect phase is now separate and short — 5 s by default, `COGNO_HTTP_CONNECT_TIMEOUT` — and
> capped at your value when yours is smaller, so lowering `timeout` still lowers everything.
>
> **And the connection walks address families.** One address per family, IPv6 then IPv4 by
> default, falling through on a dead connect *or* a dead TLS handshake — the second one is the
> case the stack below does not handle, because anyio's RFC 6555 race ends when the TCP connect
> wins and the handshake runs on that winner alone. `COGNO_HTTP_IP_FAMILY=auto|ipv4|ipv6`
> (default `auto`) if your network wants the decision made for it; an unrecognised value falls
> back to `auto` rather than failing a send.
>
> Two things this changes for you as an integrator. The worst case for an unreachable provider
> is now *families × connect* (2 × 5 s) instead of one full `timeout`, and on Telegram the retry
> above it makes that 4 × 5 s before you see `ok=False` — bounded, and no longer multiplying a
> dead family's wait. And when nothing connects, `SendResult.error` reads
> `ip_family_exhausted (ipv6: ConnectTimeout; ipv4: ConnectError)`: the families that were tried
> are named, because an error that does not say which one failed makes the next person guess.
> The host is deliberately absent from that string — an Evolution `base_url` is a tenant's own
> instance.

> **An answer has a ceiling: 32 MiB and 300 seconds** (`cogno_gateway.net.MAX_ANSWER_BYTES`,
> `MAX_ANSWER_SECONDS`), whoever answers. Past either, or in a coding nobody asked for, the rest is not read:
> the call fails with `AnswerReadError`, an `httpx.RequestError`, and an `event=answer_not_read` line. So it does when the connection is lost after the answer began, except for a `GET`,
> which keeps the HTTP client's own error.
>
> After a `send` that is `SendResult(ok=False, error="AnswerReadError")`, and it means that the message **may have
> arrived**, whatever the status was: `relay.delivery.may_have_arrived` says so, and nothing here sends it again.
> If you read `error` yourself, read it as you read `ReadTimeout`. `fetch_media` raises it. A file of 16 MiB is
> 21.3 MiB in Evolution's base64, and the largest that comes through there is just under 24 MiB. A host that takes
> heavier files sets `MAX_ANSWER_BYTES` once, when it starts.

---

## 4. Channels

| Channel | `kind` | Config | Notes |
| --- | --- | --- | --- |
| Telegram | `"telegram"` | `token` (bot), `secret` (webhook) | Bot API over httpx |
| WhatsApp (Evolution) | `"evolution"` / `"whatsapp"` | `base_url`, `token` (apikey), `instance`, `secret` | **unofficial** (QR/Baileys) — dev/testing |
| WhatsApp (Cloud) | `"whatsapp_cloud"` / `"cloud"` / `"meta"` | `token` (access token), `instance` (phone number id), `secret` (app secret), `extra["verify_token"]` | **official Meta Cloud API** — production/compliance |
| Web | `"web"` | `secret` (optional) | the cogno-cloud-ui `{session_id, message}` ⇄ `{session_id, response}` contract — `send` returns a dict via `serialize(...)` |

> **WhatsApp provider is pluggable** behind the `Channel` port: **Evolution** (free,
> unofficial) for dev, **Cloud API** (official) for production. The host picks per
> tenant.

### WhatsApp Cloud — reactive model & the 24h window

A user message opens a **24h customer-service window**. Inside it you reply
**free-form** (text/media/reaction), for free. A **proactive** message *outside*
the window (e.g. an appointment reminder) must use a pre-approved **template**:

```python
from cogno_gateway import OutboundMessage, Template

# inside the window (the user just messaged) — free-form:
await deliver(cloud, to, OutboundMessage(text="Confirmado para 3ª às 14h ✅"))

# outside the window (proactive reminder) — pre-approved template:
await deliver(cloud, to, OutboundMessage(template=Template(
    "appointment_reminder", lang="pt_BR", params=["3ª feira", "14h"])))
```

*Deciding* free-form vs template (is the window open?) is **host policy** — you
track the user's last-inbound timestamp. The adapter just supports both sends.
The GET webhook handshake is `cloud.verify_subscription(mode=, token=, challenge=)`;
the POST signature is `cloud.verify(headers=, body=)` (HMAC-SHA256).

---

## 5. Multi-tenant

`ChannelConfig` is host-injected per tenant (resolve creds from your DB/secrets
store and build the channel per request, or cache per tenant). The gateway never
reads a database, an env var, or a secret on its own. For many tenants behind one webhook
route, see section 8.

---

## 6. The address you are reached at

The address you hand to `EvolutionWhatsAppProvisioner(webhook_base=…)` and
`TelegramWebhookRegistrar(webhook_base=…)` is also the one the links of a message are built on. On a
real domain it never moves and a variable is enough. Behind a tunnel it does, so ask for it when you use
it, with `cogno_gateway.public_url`:

| You are | Call | Network |
| --- | --- | --- |
| starting the process | `urls.warm_cache()` | one blocking ask |
| building a link, inside a turn | `urls.link_base(port, url_envs)` | never: a cache, refreshed in the background |
| telling a person an address, as a fact | `urls.live_link_base(port)` | never, and `""` unless the tunnel is live |
| about to WRITE the address into a provider | `urls.resolved_url(port, url_envs)` in a thread, then `probe_url(url)` | asked now, twice |

Two public addresses on one local port are told apart by the NAME of the tunnel: list it in
`PublicUrls(skip_tunnels=("…",))`, so it is never picked by port, and read it with
`named_link_base(name, url_envs, fallback=…)`.

`NGROK_API` says where the agent answers (`http://localhost:4040/api` by default). `NGROK_API=off` says
there is none and nothing is asked, which is also what a test run wants.

`probe_url` answers `None` when there is nothing to ask. Do not count it as a failure, and count more
than one `False` in a row before you raise an alarm: a restart is a few seconds of `502`.

### Pointing the Telegram bots back at it

`telegram_webhook_sweep.sweep_pass` is one pass over your enabled channels. Schedule it (15 minutes is
the default of `sweep_interval_s()`; `COGNO_TELEGRAM_WEBHOOK_SWEEP_SECONDS=0` turns it off), and give it:

- `channels`, an object with `list_all_enabled()`: rows with `provider`, `tenant_id`, `webhook_key` and
  `credentials` (`token`, `secret`), already decrypted;
- `resolve`, asked on EVERY pass, in a thread: `lambda: urls.resolved_url(port, url_envs)`. An address
  read once at boot is the dead one after it changes;
- `fingerprint`, the digest a log line names a tenant by. Without it the line says `tenant_sha=-`; the
  id itself is never written.

It is a WRITER on a third party. Two processes that resolve different addresses (a staging copy, an old
unit still running) take every bot from each other on every pass, so run it in exactly one.

---

## 7. An address somebody else typed

If a customer can type a `base_url` (or a mail server, or an image address your server fetches), hold it
to `cogno_gateway.outbound_address` at BOTH moments:

1. **At the save.** Check every entry of `address_fields(config)`, not a list of names you know:
   `await guard.url_destination(value)` must be `PUBLIC`. Then store `PUBLIC_ONLY_KEY: True` beside it, and
   drop that key from whatever the caller sent: the mark is yours. An operator who runs a messaging
   service on the same machine is a normal deployment: save that address without the mark.
2. **At the use.** Build a marked channel from
   `guard.guarded_channel_class(cls, public_only=True, on_refused=…)`. It checks the address before every
   call, so a name that moved to an internal address since the save is refused with
   `SendResult(ok=False, error="destination_not_public")`, or `GatewayError` from `fetch_media`. For a
   destination that is no channel, `await guard.marked_host_is_internal(block, port=587)`: `True` means "do
   not connect".

| Parameter | What it is | If you leave it out |
| --- | --- | --- |
| `own_urls` | readers of the addresses YOU are published on, ONE address each: what answers there is this same server. `""` is "there is no such address"; one that raises, or answers what names no host, refuses every destination until it is mended | an error: say `()` if there is none |
| `resolver` | `async (host, port) -> [address, …]` | the lookup the connections themselves make |
| `is_public` | `(address) -> bool`, the rule on one literal address | the public internet and nothing else |
| `on_refused` | `(surface, state)`, told of each refusal | one `outbound_address_refused` WARNING, with no address |
| `allow_unresolved` (of `marked_host_is_internal`) | `True`, and only `True`, leaves a name that gives no address to the client, which reports it; the rule then says nothing about that connection | it is refused, like everything that is not `PUBLIC` |

What a replacement answers is believed, and what it fails to answer is a refusal: only `True` is public, a
rule that raises has not said yes, an empty answer is no address, and an address of this machine is refused
whatever the rule says.

**The client you use must not undo it.** `url_destination` reads a URL with httpx's own parser and looks up
the name httpx connects to, byte for byte, so fetch with httpx, with redirects off, and over
`guard.public_transport()`. Give `host_destination` the host exactly as your client will be given it, final
dot included; one with a space around it, or a name in brackets, is `invalid`. What each call is promised:

| Call | Promise |
| --- | --- |
| whatever runs over `guard.public_transport()`, which includes the Cloud media download of a MARKED channel | the address being connected to is public |
| the other calls of a marked channel | the address was public when it was asked about, right before the call |
| a channel with no mark | nothing about its `base_url`: the operator answers for it. A Cloud media download is still refused when that address is found public and the second URL is not, and when the check could not tell |

NAT64 and split DNS: an address in `64:ff9b::/96` is judged as the IPv4 one it carries. One in the
local-use prefix `64:ff9b:1::/48` is refused, because where its IPv4 bits are is known only to whoever
runs it; a network that needs it gives its own `is_public`.

---

## 8. Many tenants, one webhook route

`cogno_gateway.ingress` holds the parts between your route and your turn. Bind your choices once and hand the
result to both functions that build channels:

```python
from functools import partial
from cogno_gateway.ingress.factory import build_channel, build_registry, sync_channel


def held_to_the_rule(cls, *, public_only, tenant_id):        # `guard` is the OutboundGuard of section 7
    return guard.guarded_channel_class(cls, public_only=public_only)


build = partial(
    build_channel,
    digest=my_digest,                        # (text) -> short digest, for every log line
    guarded_class=held_to_the_rule,          # without it, a row with a typed address is not built
    allow_unverified=("web",),               # only if the widget is behind your own login
)
registry = await build_registry(store, build=build, digest=my_digest)          # when the process starts
await sync_channel(registry, store, tenant_id, provider, build=build)          # after every save
```

- **The path's key finds the channel, and `verify()` authenticates the delivery.** Ask `registry.get(key)`
  first, and answer an unknown key like any other 404. Never log the path.
- **What a passed check proves.** The Cloud API signs the body. Telegram, Evolution and the web widget send a
  shared secret, which proves the caller and not the body. In every case who wrote the message is a field of
  the body.
- **Refuse a wrong secret before you read the body**, where the secret is in a header. The body is read after that,
  under a cap of yours, and verified as always:

  ```python
  from cogno_gateway.ingress.capabilities import proof_is_a_header

  if proof_is_a_header(entry.provider) and not entry.channel.verify(headers=headers, body=b""):
      return 403
  body = await read_at_most(request, your_cap)                      # both yours
  if not entry.channel.verify(headers=headers, body=body):
      return 403
  ```

- **Tell whoever runs the process which channels did not open.** `registry.left_out()` is every `(tenant, provider)`
  whose row is enabled and has no live channel. A contact of one of those is not written to on the only channel the
  tenant has left, where their id is somebody else's: `for_provider` answers `None`, and nothing is sent.
- **Your own layer around the channels goes in `wrap`**, and in both functions: a layer given to `build_registry`
  alone is gone after the next save. It is one function, so it holds all of them, and the last one you put is the
  first one a send meets. Put the send ledger first and a guard after it, and a send that the guard refuses leaves
  no mark in the ledger:

  ```python
  def layers(channel, tenant_id):
      channel = wrap_channel(channel, ledger=ledger, tenant_id=tenant_id, armed=is_armed(tenant_id),
                             echoes=lambda name: name == "whatsapp").channel
      return my_guard(channel, tenant_id)

  registry = await build_registry(store, build=build, wrap=layers, digest=my_digest)
  await sync_channel(registry, store, tenant_id, provider, build=build, wrap=layers)
  ```
- **The key of a conversation is stored data, and it is one key per id, not per person.**
  `session_id_for(tenant_id, channel, sender)` gives the same text for one WhatsApp number with its country
  code, whatever its punctuation and whatever device it was sent from (with `00` or `(0)` in it, it is another
  text and another key). It does not join two ids of one person:
  the opaque id that hides a number (`<id>@lid`, or the Cloud API's `US.<id>`) is not the number, and a
  Brazilian number with the ninth digit is not the one without it. If you know that two ids are one person,
  choose one before you call.
- **Handle `AmbiguousId` wherever you compose a key, the presence events included, and RECORD the message.** It
  is raised for a sender that could be read as somebody else's conversation, or that is not clearly one contact.
  Run no turn for that delivery, and answer the provider as usual so that it does not send it again. From then
  on you hold the only copy, and with no record the message vanishes: nobody is told that somebody wrote.

  ```python
  try:
      session_id = session_id_for(entry.tenant_id, message.channel, message.sender)
  except AmbiguousId as refused:
      await failures.record(                     # your InboundFailureSink (cogno_gateway.ingress.deliveries)
          tenant_id=entry.tenant_id, channel=message.channel, sender=message.sender,
          message_id=message.message_id, error=type(refused).__name__, fallback_accepted_by_channel=False)
      return
  ```

  Record the sender as it came, because it has no canonical form, and compare or erase it by that same text. The
  record has no field for what the person wrote: if somebody is to answer it, keep the message where you keep the
  others. A presence event holds no message, so there you only return.
- **A key that two channels claim opens for neither**, until one of them has another key. Make the stored key
  unique, and watch for `event=webhook_key_claimed_twice`.
- **Write a provider's name in lower case, one row per name.** The registry reads `whatsapp_evo` and
  `WhatsApp_Evo` of one tenant as one channel. If your table holds both with the same key, the last one read
  answers and no line in the log says so.
- **Schedule with `schedule_deliveries(gateway, result, background.add_task, digest=my_digest)`.** It writes
  `event=inbound_accepted` before the 202, with the message id as a digest because it may hold the contact's
  number, and with `inflight` it counts the delivery before the task exists, so a shutdown can wait for it.
- **`InboundWindow` has no default numbers.** `wait_s` is the quiet that ends a burst, `max_s` the limit while
  somebody is typing, `absolute_max_s` the limit for everything, and `max_messages` the most one turn joins:
  the next message opens another window.
- **Say how much of what one sender wrote is read** (`cogno_gateway.ingress.ceiling`), twice. Call
  `bounded_message(message, max_chars=...)` as soon as it is parsed, before anything reads the text, and
  `bounded_turn(text, max_chars=..., channel=...)` right before the turn: a window joins several messages, and a
  recording is text only after it was transcribed. Over the ceiling the beginning is read. Neither number has a
  default.
- **`was_forwarded(message)`** says that the provider marked it as passed on. What it asks for may be somebody
  else's words, so do not take it for what its sender decided.
- **`match_unstamped`** on `DirectoryChannelIdentityStore` lets a contact with no channel recorded match on
  any of them. A web visitor chooses its own id, so leave it off if your contacts hold phone numbers.
- **`canonical_vote(options, selected, search_name=...)`** reads a poll vote by the exact option. Pass your own
  search to accept another spelling: only an answer whose `outcome` is `"sure"` counts, so let it be sure only
  when one option matches. Each option counts once per voter. Whether this person may vote, and whether the
  poll is still open, are yours to check before you store it.
- **The registry lives in one process.** With several workers, tell the others after a save, or a replaced key
  keeps working in them until they restart.

---

## 9. What a room remembers

`cogno_gateway.rooms` keeps other people's text, so no limit and no retention has a default. Build the pieces
once, when the process starts:

```python
from cogno_gateway.rooms.buffer import RedisRoomBuffer, RoomLimits
from cogno_gateway.rooms.history import KeepingRoomBuffer, history_expiry_sweeper
from cogno_gateway.rooms.keys import PERSON, KeyFamily, RoomKeys

keys = RoomKeys(room_prefix="room", private_prefix="dm",
                families=(KeyFamily("outbox", PERSON),))              # every OTHER key you write, or ()
limits = RoomLimits(lines=12, lines_ttl_s=4 * 3600, line_chars=500, bot_ids=1000, bot_ids_ttl_s=7 * 86400,
                    offtopic_hits=3, offtopic_window_s=600, mute_ttl_s=1800, slot_chars=1000)
buffer = RedisRoomBuffer(redis_client, keys=keys, limits=limits)

# only if some rooms keep a longer history:
buffer = KeepingRoomBuffer(buffer, my_history_store, enabled=history_is_on, redact=mask_personal_data,
                           max_chars=500)
sweep = history_expiry_sweeper(my_history_store, retention_days=30, loaded_retention_days=180)   # run it daily
```

**What it does not do for you**

- **A message deleted in the chat is not removed.** The package does not hear of the deletion, so the text stays in
  the room's lines until newer ones push it out or the room goes quiet for `lines_ttl_s`, and in the longer history
  until its retention ends, unless you call a removal. The removals it offers are of a person, a room or a tenant
  (`purge_author`, `purge_room`, `purge_tenant`); there is none of one message. If a deletion in the chat must
  reach the history, delete that row from your own table, by tenant, channel, room and message id.
- **A redelivery is recognised for `lines_ttl_s`, counted from the first delivery.** That is four hours with the
  numbers above, and a new line in the room does not extend it. Inside that time a message delivered again adds
  nothing, even after its line was purged. After it, the same delivery is new: it can duplicate a line that is
  still in the room, or bring back text that was purged. Give `lines_ttl_s` at least the time your provider goes on
  retrying. A purge of the whole tenant forgets the ids at once.
- **It does not know which members are bots.** What reaches `append` is kept: leave them out before you call it.

**What you provide**

- **Keys.** Build ONE `RoomKeys` per deployment. `families` is required: list every other key family you write
  about a room, a person or a tenant (`KeyFamily(prefix, shape)`), or say `()`. A family that is not listed
  outlives the purge. Write those keys with `RoomKeys.family_key`, so their ids are encoded like the rest; it
  raises `RoomKeyError` for an id that is blank or is neither text nor a whole number. There is no other way to
  spell a key, and nothing is migrated: a key written another way is never read and leaves by its own TTL.
- **Redis 6.2 or later** (`GETDEL`), with an asyncio client that has `pipeline(transaction=True)`. **Not Redis
  Cluster**: a room's lines and the bot's ids are written in one transaction, and the purge of a person runs a
  script over both keys, which a cluster may hold on different nodes.
- **The table of the longer history** is yours, behind `GroupHistoryStore`. A room is a tenant, a channel and an id,
  so the CHANNEL belongs in the primary key: `(tenant_id, channel, group_id, message_id)`. Without it, two channels
  that give a room and a message the same ids share one row, and the second line is lost. Every method
  about a room filters by the three; `purge_room_id` alone takes a room's id out of every channel.
  `InMemoryGroupHistoryStore` shows each answer, and is for development and tests.

**What to decide**

- **A purge that raised did not finish.** `purge_author`, `purge_room` and `purge_tenant` raise when a store does
  not answer; run them again. With the longer history, `RoomPurgeError.stores` names which half failed.
  `swallow_purge_errors=True` hides a failure of the longer history: whoever asked for the erasure is told it
  happened when it did not.
- **The pause.** `mute_state` answers `MUTED`, `CLEAR` or `UNKNOWN`. There is no default: decide what your bot
  does when the store is down. Reading `UNKNOWN` as "not paused" talks to somebody you promised silence.
  `company_toggle` raises `ToggleUnreadable` for the same reason, unless you pass `unreadable_as_absent=True`.
- **Mentions.** `allowed` marks the author, and other people only for a role in `team_roles`, or for a send with
  no author when you say `team_send=True`. `named_in_notice` and `place_named` read names with your
  `NameReader`. A name of two members calls neither: `named_in_notice(...).ambiguous` says who they are, so that
  you can ask.
- **The bot's own mention.** Inside a WhatsApp text it is a number, and a model reads a number as somebody else.
  `own_mention_as_name(text, (group.bot_lid,), name)` writes the persona's name in its place, or takes the mention
  out when `name` is blank. Pass through it a line on its way to a model, and what a model wrote on its way to the
  room. If the name costs you a query, ask `carries_own_mention` first.

`tests/integration/test_rooms_redis.py` runs the Redis buffer against a real server when
`COGNO_GATEWAY_TEST_REDIS_URL` names one for tests, and is skipped without it.

---

### Speaking without being called (`cogno_gateway.rooms.live`)

- **The order.** For every line of a known member: `Unasked.hear` first, then `buffer.append`, and then, only when
  nothing called the bot, `Unasked.speak`. `hear` is what a request to stop is heard by, so it runs for the lines that
  call the bot too, and in a room whose own switch is off.
- **The switches.** `enabled` is your deployment's, `Group.chatty` the room's, `Faces` the persona's. Each one is on
  only as the literal `True`, and nothing a member writes is read before the three of them.
- **The ceilings.** `LiveLimits` has no default. The caps count ATTEMPTS, not messages: a turn that failed or was not
  worth saying spent one, and so did one the hour refused. An answer to a question the bot itself asked does not wait
  for `interval_s`; it counts in the day and in the hour, and is gone on with once.
- **The hours.** `quiet_hours(tenant_id, channel, room, now)` is yours, with the time zone of whoever lives there. Only
  the literal `False` opens; it is asked again before the send. `None` says that you have none.
- **The keys.** Declare `LiveFamilies.table()` in your `RoomKeys`, or `Brakes` refuses to be built: the purges of a room
  and of a tenant have to reach these keys.
- **Its own name.** `own_name(tenant_id, persona_id)` answers the ONE name of the persona, as a sentence may carry it.
  A turn that wrote the bot's own mention is sent with that name, and without the mention when you give no reader.
  `bot_names` is another question: every name the persona is called by, to know when a line is for it.
- **Silence by default.** A store, a buffer, a name, a history or a clock that does not answer is a reason to be quiet.
  A mark the store did not take (`Heard.hush is False`) is kept by the process that heard it, for its whole span, and
  offered to the store again, for what is left, each time that process reads a brake of any room, until the store answers.
  From the moment the store is back to that read another process does not know it, and a process that restarts before it
  loses it. A mark the store already held is not changed.
- **`run`** is your turn: the room's lock (`groups.door.room_lock_key`), its spend (`groups.door.room_spend_allows`, with
  a `share` for turns nobody called) and the instruction of `turn.mode` live there. It is cancelled at `turn_limit_s`; what
  it already committed is yours to undo. Return the reply and how the turn stopped: only a stop in `sayable_stops` is
  sent.
- **After it.** `Outcome.reply` and `Outcome.sent` are what your turn and your adapter returned, for the links you keep
  between the two.
- **Another language.** `LineReader` takes a `Words`; `PORTUGUESE` is the one that ships. No list has a default, because
  one that is missing is a brake that is not there.

## 10. Group rooms: from the webhook to a turn

`cogno_gateway.groups` decides; the host keeps the rows and runs the turn. In this order, and a «no» at any
step is silence in the room:

1. **A `MEMBERSHIP` message** (Telegram): `record_membership(store, tenant, msg, flag=...)`. Beside it,
   `read_bot_privacy` for a Telegram bot. It never becomes a turn.
2. **A room nobody registered** (WhatsApp): when `door.known_fresh(tenant, room)` is `False`, and not `None`,
   `record_room_from_message(...)`, then `read_bot_lid_and_subject(channel, room, same=...)` and
   `store.record_bot_lid(...)`. The room is closed and this message goes no further.
3. **The door**: `await door.room(tenant, room)` is the row of an OPEN room, or `None`. Build ONE `GroupDoor` per
   process. Call `invalidate_doors(tenant)` after every write to the rooms; `cache_s` is how long a room closed in
   another process may still answer.
4. **The author**: the host finds the contact. Unknown, disabled or unnamed: stop. Then
   `author_marks_allow(contact, room.persona_id)`, which reads the attribute `contact.allowed_personas`.
5. **The call**: `triggered(room, msg)`, which is `False` for a message another bot wrote. On WhatsApp, when
   `reply_may_call(room, msg)`, first look the quoted id up among the bot's own messages
   (`best_effort_replied_to_bot`, section 9) and set `reply_to_bot`.
6. **The turn**: `GroupTurn(..., mode=..., called_mode=...)`, handed on as the object. `called_mode` is your word for
   «a member asked». A turn with any other `mode`, or none, carries its room with `write_enabled` off: hold your
   tools to `turn.group.write_enabled`.
7. **The money**, holding `room_lock_key(turn)` until the turn's cost is written:
   `room_spend_allows(reader, room, session_prefix=..., share=spend_share(turn, spontaneous_share=...))`.

**A room registered by hand** says its channel: `store.upsert(Group(tenant, room, name, provider="whatsapp"))`,
since `provider` is `"telegram"` when nobody says it. To rename a room, `upsert` the row `list_groups` gave with the
new name. A room keeps the `provider` it was registered with, and `upsert` with another one raises `ValueError`; your
own store must do the same.

**The import** (`import_members`) writes nothing without `apply=True`. A participant is a contact when your `resolve`
finds one. Before it creates anybody it also compares your `person_key` of every contact kept, so that a person
kept under another spelling of their id is not created again: they are counted in `not_registered`.

| Option | What it is for | Why it is off |
| --- | --- | --- |
| `room_spend_allows(non_positive_cap_is_unlimited=True)` | operators write `0` for «no limit» | a number that went wrong leaves the room with no limit |
| `author_marks_allow(unmarked_reaches_any=True)` | a contact with no marks has no restriction | whoever was forgotten may call every persona |
| `author_marks_allow(room_without_persona_is_open=True)` | the tenant's base persona answers, and a later check settles it | without that check anybody is let through |
| `import_members(unlimited_registrations=True)` | there is no ceiling of contacts | a room of thousands is thousands of contacts |
| `import_members(register_without_seeing_the_bot=True)` | the connected number cannot be read (`ImportReport.bot_seen` is `False`) | one of the contacts created may be the bot |
| `import_members(register_over_a_contact=True)` | a contact under that id is meant to be written again | what was kept there, role included, is lost |
| `record_membership(name_from_title=...)` | the room is named after its title at once | whoever adds the bot writes a name that reaches your prompts |
| `InMemoryGroupStore(keep_history_at_birth=True)` | a room keeps its history from the first day | nobody in the room, nor its operator, decided it yet |

---

## 11. Messages outside a turn

`cogno_gateway.relay` sends nothing on its own: the host resolves who, keeps the stores and writes the words.

### A notice

`Notifier(registry, is_rehearsal=..., ...)` takes the live channels (`get`, `for_provider`) and the reader of
the rehearsal companies, or a `None` that says there is none. `alert` also needs `directory` and `address_of`.
Read `outcome.state`, never only its truth, when a person is told the result: `UNKNOWN` is neither "sent" nor
"failed". An audit row of a rehearsal says so (`REHEARSED`).

| Callable | When | If it fails |
|---|---|---|
| `prepare(channel, text, mentions, start_at)` | before a notice that marks members | the notice is not sent |
| `on_sent(RoomSend)` | a room got a message | logged, the outcome stands |
| `on_usage(Usage)` | any message left | logged, the outcome stands |
| `on_told(tenant_id, recipient, provider)` | a person was spoken to outside their turn, or may have been | logged |
| `keep_note(tenant_id, user_id, note, category)` | the person was found | logged |

A contact recorded on a channel the company does not have is refused (`no_channel`, `other_family`), also when
the company has one channel only: the same id may be somebody else there. Correct the record, not the choice of
channel.

**One person on several channels.** `PreferredChannel(PeopleRules(...))`. `attempt(row, report)` appends to
`report` what the channel answered; `outcome.answer` of the notifier is that. Keep `route.doubt` with the
message that will be tried again, and hand it back as `held=`.

### A conversation with a person

```python
relay = HumanRelay(store, wording=Wording(my_texts, "en"), roles=roles, times=times, digest=my_digest)


async def send(recipient, text):                        # of ONE company; it ANSWERS what became of the message
    return await channel_of(recipient).send(recipient, OutboundMessage(text=text))


if already_seen(dedup_key(tenant_id, channel, message_id, sender=sender)):      # before the relay, not after
    return
outcome = await relay.relay(tenant_id=tenant_id, sender_id=sender, text=text, send=send,
                            received_at=arrived - 5)    # stamped when the channel handed the message over
if not outcome:
    ...                                                 # nobody is attending them: run the turn
elif outcome.delivery is DeliveryState.NOT_SENT:
    ...                                                 # it went nowhere: tell whoever wrote it
```

What keeps a message from the wrong person is this, and all of it is the host's:

- **Stamp `received_at` when the channel hands the message over**, before a recording is turned into text and
  before any wait, in seconds of the relay's clock. It is what keeps a message for one contact out of the
  conversation with the next.
- **Take a few seconds off it: five.** A message written before the attendant read the next notice may arrive
  after it. The margin makes such a message `late`. It costs an attendant who answers within those seconds a
  second try. `tests/unit/test_relay_storm.py` has both sides, with messages that take up to four seconds.
- **Drop a repeated delivery first**, with `dedup_key`. The relay has no id of a message, so one that is
  delivered twice is carried twice, and the second time may be after the conversation changed.
- **One clock that never goes back**, for the relay, the store and `received_at`, in every process. When it goes
  back, what was written before a notice looks as if it had been written after it.
- **`send` answers what became of the message**: a `SendResult`, a `DeliveryState`, or the `SendOutcome` of the
  notifier. `None` and a bare `False` are doubts, and **a conversation begins only with a notice the channel
  accepted**: with a sender that answers nothing none ever begins, and each ends after five minutes.
  `RelayOptions(confirm_in_doubt=True)` reads a doubt as accepted, and then a message may reach the next contact.
- **`send` may be told in which session the contact wrote.** Each person is on a channel of their own, and a contact
  whom your directory does not hold has nothing that says which, except the `session_id` you gave `start`. Give the
  sender an `on_thread(recipient, text, session_id)` beside its plain call: every text to the contact goes through
  it, and every text to the attendant through the plain one.
- **Ids are text**, in every call and in the store. `relay` and `in_handoff` raise `ValueError` for a number: it
  would match no row, and the agent would answer somebody who is with a person.
- **Read the whole outcome, not only whether it is true.** `late` is true, because no turn runs, and its
  `delivery` is `NOT_SENT`: the attendant has to be told that it went nowhere. A function around the relay that
  returns a `bool` loses that. If `relay` raises, never send the message again: it may have gone.

One thing stays open. A contact who is handed to a person again before what was on its way for them arrived (the
goodbye, or a last message of the attendant) reads it in the new conversation. It was written to them, but about the
last one. It takes a new hand-off within the time of one send, so a turn of the agent in between, two seconds of it,
is normally enough. If you hand over with no turn, leave those seconds yourself.

What the host runs, and keeps:

- Call `expire` and `remind` on a timer, about once a minute. They are safe in two processes at once. `expire`
  also calls whoever is first in a line nobody called, says again a notice that ended in doubt, and gives a
  contact back after five minutes with no notice accepted. While that lasts, what they write is `queued`.
- **A button that ends a conversation** calls `finish` and reads its answer. While the notice to the attendant may
  be on its way (no `announced_at`, and less than a minute since `called_at`) it answers `closed=False`: the
  conversation is still open, and nothing was said to anybody. Offer the button only for a row with an
  `announced_at`, or say that it can be tried again in a minute.
- `HandoffStore.open`, `promote`, `call`, `mark_announced`, `record_message`, `touch`, `finish` and
  `mark_reminded` are one step each. In PostgreSQL that is a transaction that locks the attendant, and a partial
  unique index on the active row of (company, attendant) next to the one of (company, client). **Give a new
  unique index a name of its own**: `CREATE UNIQUE INDEX IF NOT EXISTS` with the name of an index you already
  have does nothing, and says nothing. `InMemoryHandoffStore` is for one process, and the library has no other.
- `called_at`, `announced_at`, `last_activity_at` and the `was` of `touch` are compared as they were given, so
  keep them with no rounding (`double precision`), or round before they enter.
- **Rows that were open before you had this package** have no `announced_at`, and would be announced again. Give
  an active one its `created_at`, once, when you switch. Only those: in a row opened since, a missing
  `announced_at` says that the attendant may not know, and after a minute they are told again.
- **`on_finish` runs for the endings that go through `finish`**: the attendant's word and your button. It does not
  run when `expire` ends a conversation (too long in line, silent, five minutes with no notice accepted), nor when
  the notice certainly did not reach the attendant. What has to be kept of every ending is read from the store.
- **What a contact wrote while waiting, and nobody read, is yours to deliver.** Once the conversation ended, those
  lines are carried no more: not after the goodbye, and not in another conversation. They belong to the contact and
  stay in the store. On the contact's next turn, give them to your agent as "not read", once, or the contact has to
  write everything again:

  ```python
  kept = await store.messages(row.tenant_id, row.id)      # `row`: a closed one of this contact, from your own table
  unread = [text for direction, text in kept if direction == CLIENT_IN]
  ```

  In a row that closed with no `announced_at` nobody read any of them, and the log does not say so. In one that has
  it, `CLIENT_IN` is everything the contact wrote, and `event=relay_lines_not_carried` says how many of the lines of
  the wait the attendant did not get, not which: give them as "may not have been read".
- **Conversations are kept until you delete them.** No row and no message expires, and the library has no call that
  deletes one: `InMemoryHandoffStore` keeps them as long as the process lives. They are words of people. In your own
  store, delete the closed rows (`CLOSED_STATUSES`) and their messages by age, after the "not read" were delivered,
  and all of a person's or a company's when it is erased.
- `reasons=` is the closed set of what `start` may write as `reason=` in a log line. Without it the line says
  `other`.
- `RelayCommands.search_name` takes the host's search by name, so a slip of the ending word is not carried to
  the contact. Without it only an exact word is a command.

### The team answers from its own phone

Wrap each channel with `wrap_channel` and check the `state` it answers: `NO_STORE` is an armed company whose own
messages will look like the team's. On a message that left the account, `classify` and, for `team`,
`record_team_message`. On a message of the contact, `hold`, and `agent_may_answer(state, when_unknown=...)`: with
the store down, `False` silences the agent in every conversation and `True` may answer over a person.
`sending_s` has to be longer than the longest send. A timer goes through `due_conversations` and `claim`; a claim
with `known=False` is not an empty one.

The ledger runs scripts: Redis from 2.6.12 on (`EVAL`, `SET … EX`), and not a cluster, which refuses a script
whose keys are in different slots. Its keys hold words of people: whoever erases a person or a company goes
through the five families of `LedgerFamilies`. `COGNO_GATEWAY_TEST_REDIS_URL` runs
`tests/integration/test_relay_ledger_redis.py` against a server for tests.

### A file behind a link

The route calls `claim`, answers the same to every refusal, and logs `token_digest(token)` and `claim.reason`.
The retention sweep passes `pinned=`, the tokens a scheduled message still points at; `pinned=None` erases
nothing.
