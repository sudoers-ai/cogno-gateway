# cogno-gateway

**Messaging transport edge for the [Cogno](https://github.com/sudoers-ai/cogno-anima) cognitive pipeline** — Telegram / WhatsApp (Evolution) / Web channel adapters behind a normalized, content-typed message model.

`cogno-gateway` is the **sibling of [`cogno-vox`](https://github.com/sudoers-ai/cogno-vox)**: where vox converts audio ⇆ text, gateway converts **channel messages ⇆ a normalized model**. Pure transport — it verifies a webhook, parses the provider payload, fetches media, and sends a reply. It does **not** orchestrate the pipeline, read a database, or run an HTTP server.

> Status: **alpha** — Telegram, WhatsApp (Evolution), and Web channels + the unit suite are in place.

```
webhook → verify + parse_inbound → [audio? fetch_media → vox STT] → PIPELINE (host)
        → reply → [vox TTS] → send
```

## One port, pluggable channels

Every adapter satisfies the `Channel` protocol — `verify` · `parse_inbound` · `fetch_media` · `send` · `send_typing` — so the host treats Telegram, WhatsApp, and Web uniformly:

```python
from cogno_gateway import create_channel, ChannelConfig, OutboundMessage

tg = create_channel("telegram", ChannelConfig(token=bot_token, secret=hook_secret))
wa = create_channel("whatsapp", ChannelConfig(base_url=evo_url, token=apikey, instance="tenant1"))
web = create_channel("web")     # the cogno-cloud-ui {session_id, message} contract

msg = tg.parse_inbound(payload)                 # → InboundMessage (content-typed)
sent = await tg.send(msg.sender, OutboundMessage(text="resposta"))   # auto-chunked
if not sent.ok:                     # a send that failed is RETURNED, not raised
    log.warning("reply not delivered: %s", sent.error)      # "404 …", "ReadTimeout", "credential_invalid"
```

**Check `ok` on every send.** A provider that refuses, a network that is down and a credential no
request can carry all come back as `SendResult(ok=False, error=…)`, and a reply whose `ok` nobody reads
is lost in silence. `error` never holds the credential.

## Rich, content-typed messages

`InboundMessage.kind` is a `MessageKind`: `TEXT · IMAGE · AUDIO · VIDEO · DOCUMENT · LOCATION · REACTION · STICKER · INTERACTIVE · POLL_VOTE`. So a host handles **reactions** (emoji + target message id), **media** (a `MediaRef` resolved lazily via `fetch_media` — e.g. to feed audio to cogno-vox), **quick-reply buttons** (send `OutboundMessage(buttons=[Button(...)])`; the tap returns `kind=INTERACTIVE` with `selection.id`), replies, and plain text uniformly across channels.

To **send a poll**, attach a `Poll` to `OutboundMessage(poll=Poll(question, options, multiple=False))` — a question with 2–12 named options (validated at construction; the vote returns by option name). **WhatsApp** via `EvolutionChannel` sends it (`message/sendPoll`), and **Telegram** sends it natively and **non-anonymous** (`sendPoll` with `is_anonymous=false`, so a `poll_answer` carries the voter) — Telegram caps a poll at 10 options (Bot API 7.0), so a poll with more is refused with `error="poll_unsupported"` and no call rather than truncated. On a Telegram send, `SendResult.poll_id` carries the created poll's id (the key Telegram's `poll_answer` names votes by). `WhatsAppCloudChannel` and `WebChannel` have no poll surface and return `SendResult(ok=False, error="poll_unsupported")` with no outbound call.

To **read a poll vote**, a `kind=POLL_VOTE` message carries a `PollVote` in `poll_vote`. **WhatsApp** via `EvolutionChannel` parses it from a `pollUpdateMessage` (decrypted against the creating message): `poll_message_id` is the id of the message that created the poll (the key to look it up by), and `selected` is the chosen option names as a tuple — or `None`, meaning the vote was **unread** (an empty or undecryptable WhatsApp vote), never an abstention. **Telegram** parses it from a `poll_answer` update: `poll_id` names the poll (Telegram carries no message id for a vote, so `poll_message_id` stays `""`), the voter's id is the message `sender`, and the chosen option **indices** ride in `option_ids` as a tuple of ints, order preserved. A **present, empty** `option_ids` is a retraction (`retracted=True`, `option_ids=None`); an absent/non-list list, or any non-index entry, leaves the whole vote unread (`option_ids=None`), never a partial read. `option_ids` (Telegram indices) is kept **separate** from `selected` (WhatsApp names), so neither field ever carries the other's meaning — a host maps indices or names to the poll's canonical options per channel. Telegram delivers a vote only once the webhook subscribes to `poll_answer`, which the registrar now does.

To **send** media back, attach a `MediaRef` to `OutboundMessage(media=[...])`. A JPEG or PNG (the `cogno_gateway.IMAGE_MIMES` set) is delivered as a **visible image** on every channel — Telegram `sendPhoto`, WhatsApp `sendMedia` with `mediatype: image`, Cloud API `type: image` — so it shows inline in the chat rather than as a file to download. Any other MIME, WebP included, or a `MediaRef` with no MIME, still goes as a document. On WhatsApp via Evolution a document shows `MediaRef.filename` to the recipient; without one it gets a default for its type (`documento.pdf`), and on Telegram and WhatsApp its `caption` goes with it.

To send an **animation** that plays by itself, attach an `AnimationRef(data=<bytes>)` or an `AnimationRef(url="https://…/file.gif")` the same way. WhatsApp via Evolution shows it as an animated sticker, with no caption (bytes must be an animated WebP; an address ends in `.gif` or `.webp`). Telegram uses `sendAnimation`, with the caption (a GIF or an MP4). Where it cannot play, the send returns `SendResult(ok=False, error="animation_unsupported")` with no outbound call.

To **@-mention members** in a group reply, list them in `OutboundMessage(mentions=[Mention(user_id, label)])` and place each one's `channel.mention_token(user_id, label)` in the `text` — the host composes the text with the token and never writes an `@` by hand:

```python
from cogno_gateway import Mention
tok = wa.mention_token(author_jid, "Ana")                      # "@5511999999999" on WhatsApp
sent = await wa.send(room_jid, OutboundMessage(text=f"{tok} done ✅", mentions=[Mention(author_jid, "Ana")]))
if not sent.ok:
    log.warning("reply not delivered: %s", sent.error)
```

`mention_token` is the single definition of how a mention appears per channel. On **WhatsApp** via `EvolutionChannel` it is `"@" + <id digits>` (WhatsApp shows each member the contact's own name in place of the token); `EvolutionChannel` then sends `sendText` with `"mentioned": [<ids>]`, only on the chunk that carries the tokens, and never `mentionsEveryOne`. At most `MAX_MENTIONS` (3) per message — more raises `ValueError` before any call. A **LID** (`<digits>@lid`) cannot be mentioned in this Evolution version, so its token is the plain label and it is left out of `mentioned` (mention a member by the phone JID the parser exposes as `author`). On **Telegram** the token is the plain `label` too, but `TelegramChannel.send` notifies the member with a `text_mention` entity placed **over** that label on `sendMessage`, carrying their numeric `user.id` — so a member with no public `@username` is still pinged. The entity `offset` and `length` are in **UTF-16 code units** (an emoji is a surrogate pair, counting as two); the gateway sets no `parse_mode`, so the entities are the only parse surface and the text is sent literally. The same `MAX_MENTIONS` and `event=mention_token_absent` rules apply. The **WhatsApp Cloud API** (no groups) and the **web widget** still return the plain `label`, send the text as-is, and log `event=mentions_unsupported` (no id). See [`docs/HOST_INTEGRATION.md`](docs/HOST_INTEGRATION.md#3-replying-outbound).

## The "typing…" indicator

`await channel.send_typing(recipient)` shows the contact that a reply is on its way. It is **best-effort and ephemeral** — the outbound twin of inbound presence (`parse_presence`): one provider call, no retry, a short timeout, and never a `SendResult` or a message id. The provider expires the indicator a few seconds after the call, so a host that wants it to persist for the length of a turn **calls it on a loop** (a ~4s keepalive) and stops when the reply is sent. A failure is swallowed and reported as `False`, never raised — a typing indicator must not break the turn running behind it.

| channel | `send_typing` | provider call |
| --- | --- | --- |
| `TelegramChannel` | `sendChatAction` with `action: "typing"` | yes → `True` |
| `EvolutionChannel` (WhatsApp) | `/chat/sendPresence` with `presence: "composing"` | yes → `True` |
| `WhatsAppCloudChannel` | no-op (presence is not a business-webhook capability) | none → `False` |
| `WebChannel` | no-op (the reply is the HTTP response; nothing to signal between requests) | none → `False` |

`send_typing(recipient, recording=True)` asks for the "recording audio" variant where the channel distinguishes it (Telegram `record_voice`, Evolution `recording`) — for a voice-note reply. The `False` return of a channel that has no typing surface is the signal a keepalive reads to **stop looping** rather than spin.

A long PRIVATE reply's chunks can also be spaced apart on the way out, so they read as typed rather than pasted at once — that is `ChunkPacing`, off by default; see [`docs/HOST_INTEGRATION.md`](docs/HOST_INTEGRATION.md#3-replying-outbound).

## 1:1 by default — groups when the host opts in (Telegram and WhatsApp via Evolution)

By default every adapter drops group traffic at parse (Telegram `group`/`supergroup`, Evolution
`@g.us`, WhatsApp Cloud a message carrying a `group_id`), so a host only receives 1:1 messages.
`InboundMessage` carries the fields a group needs — `conversation_id` (where to answer), `author`
(who spoke), `mentions_bot`, `reply_to_bot`, `author_is_bot` — keyword-only and at the 1:1
default, so a 1:1 message prints and compares exactly as before. A Cloud `group_id` that names no
group (absent, `null`, empty, blank) stays 1:1.

**Telegram, since 0.1.4:** `ChannelConfig(accept_groups=True, bot_username="@your_bot")` lets a
group message through with those fields filled — `sender` is the ROOM, `author` the member, and a
mention is read from the message's entities in UTF-16 offsets. `OutboundMessage(reply_to_message_id=…)`
threads the reply to the message that called the bot. Off (the default) is 0.1.3 byte for byte.
Since 0.1.6 the same switch also reports THIS bot joining or leaving a room, as one
`MessageKind.MEMBERSHIP` message (`my_chat_member`, which the registrar now subscribes to, and the
service messages), so a host can register a room the moment the bot is put in it. Since 0.1.28 it
also reports members OTHER than the bot joining a room, as one `MessageKind.GROUP_JOIN` message
carrying the newcomers' ids (and display names where the provider gives them) — on Telegram
(`chat_member` / `new_chat_members`) and on WhatsApp (Evolution `group-participants.update`).
See [`docs/HOST_INTEGRATION.md`](docs/HOST_INTEGRATION.md#2-receiving-inbound).

## Markup per channel, decided once

Bold is written differently on every transport: `*one asterisk*` on WhatsApp, `**two**` in
markdown, and nothing at all on a surface that renders no markup. Write markdown and the adapter
converts on the way out (`to_channel_markup`) — the gateway is the only layer that knows which
channel the text is going to. It is a delimiter swap, never a markdown renderer: arithmetic,
globs and unpaired markers reach the contact exactly as written. Each cell of the table carries
the reason it holds the value it does, so it can be turned when the surface changes.

Since 0.1.7 a markdown **table** gets the same treatment on WhatsApp, Telegram and web, none of
which renders one: a table (a header row, its `|---|` delimiter row, the rows) is sent as a list — the header's
cells on the first line, then one `• a — b — c` line per row (`tables_to_lists`). Text with no
table is the same string, a fenced code block is never touched, and `markdown`/`plain` keep it.

## Reading an exported conversation

A person can export a WhatsApp conversation from the app and hand over the file.
`cogno_gateway.whatsapp_export` reads it, the `.txt` or the `.zip` that holds it, into dated messages
with an author:

```python
from cogno_gateway.whatsapp_export import DATE_ORDER_UNKNOWN, ExportRefused, read_export

try:
    export = read_export(data, tz)              # tz: the clock of the phone; the file does not say
except ExportRefused as refused:
    if refused.code == DATE_ORDER_UNKNOWN:      # "5/6/31": ask, then read_export(..., date_order="dmy")
        ...
for line in export.lines:                       # only what a person wrote in words
    print(line.n, line.name, line.at, line.text)
```

It is pure (bytes in, no network, no log, nothing on disk) and treats the file as untrusted. The
order of day and month is decided by the whole file, never guessed; notices, omitted files and
deleted messages are counted, not returned.

**An export does not prove who wrote what.** It is a plain text that whoever hands it over can edit,
and a header inside a message that fits the order of time cannot be told from a real one. A name in it
is what the file SAYS: never use it to identify a person or to authorise anything. Headers that go back
in time are left out and counted in `backdated` and `left_out`; a file with many of them is one to ask
about.

## What a host keeps of a reaction, a poll and a photo

The adapters hand a host an event; three small modules say what to keep of it. Each is a contract with
an in-memory double for development and tests: the gateway still opens no database, so a host that runs
more than one process brings its own adapter over one. Import them by module.

- **`cogno_gateway.turn_reactions`**: `TurnReactionStore`, one standing 👍/👎 per (turn, member). In a
  room every member has a vote, and the same member changing their mind replaces it.
- **`cogno_gateway.polls`**: `PollStore`, the poll that was sent, found by the id the provider gave it,
  and one standing vote per member. `tally` counts them: a vote that was **not read** is reported in
  `unread` and never as a `0` for an option, and a vote taken back in `retracted`.
- **`cogno_gateway.media_carry`**: `GroupMediaCarry`, the photo or document a member drops in a
  room just BEFORE calling the bot. It is kept in memory for two minutes, for that author in that room
  only, and handed over once, to the message that calls the bot.

## Reaching the provider: two budgets, and a family that answers

A reply is lost the same way whether the provider refused it or the connection never finished
being made. The second one had no code: every adapter passed `ChannelConfig.timeout` to httpx as
a single number, which httpx spreads over connect, read, write and pool alike — so an address
that never answers could spend the whole budget a slow provider was meant to have. The two are
now separate: **connect is short** (5 s, `COGNO_HTTP_CONNECT_TIMEOUT`), **read stays where you
set it**.

The address selection is explicit too, and it is not the happy-eyeballs you may assume is under
you. anyio *does* race the **TCP** connect across families (RFC 6555) — but `httpcore` then runs
the **TLS handshake** on the single stream that won that race, with no address left to go back
for. An IPv6 address that completes the TCP handshake and then black-holes the TLS one wins the
race precisely *because* it answered fast, and hangs there while the working IPv4 address is
never tried. So `cogno_gateway.net` walks the families itself, across **both halves of the
bind**: one address per family, IPv6 then IPv4, each attempt on the short connect budget,
falling through on a dead connect *or* a dead handshake. `COGNO_HTTP_IP_FAMILY=auto|ipv4|ipv6`
(default `auto`) if you would rather decide. Certificates and SNI still name the provider — the
address is chosen below the origin, never by rewriting the URL.

And an answer has a ceiling: at most 32 MiB of one are read (`cogno_gateway.net.MAX_ANSWER_BYTES`, as they come and
as they open) and for at most 300 seconds (`MAX_ANSWER_SECONDS`). A media file of 16 MiB is 21.3 MiB of base64. An answer is asked for in gzip,
or plain for a caller that asks for that, and no other coding is opened. What is not read to its end is an
`AnswerReadError`: the request went out, so a message may have arrived, and it is not sent again.

## Decoupled from cognition & audio

The gateway imports neither `cogno-anima` nor `cogno-vox`. Inbound audio comes back as **bytes** (`fetch_media`) for the host to run through vox STT; a voice reply is just `OutboundMessage(audio=tts_bytes)`. The host wires the two edges to the pipeline.

## WhatsApp: two providers, one port

WhatsApp is pluggable — the host picks per tenant:

- **`EvolutionChannel`** (`"evolution"`) — Evolution API, unofficial (QR/Baileys), free, full-featured; good for dev/testing.
- **`WhatsAppCloudChannel`** (`"whatsapp_cloud"`) — the **official Meta Cloud API**, for production/compliance: HMAC webhook verification, free-form replies within the 24h service window, and **template** messages for proactive sends outside it (`OutboundMessage(template=Template(...))`).

## Pairing a WhatsApp account (Evolution QR)

`EvolutionChannel` talks to an instance that already exists. `cogno_gateway.provisioning` is the
half that **brings one into existence**: create it, hand back the QR to scan, poll the connection
state, keep the return address alive, and tear it down.

```python
from cogno_gateway import EvolutionWhatsAppProvisioner

prov = EvolutionWhatsAppProvisioner(
    base_url=evo_url, api_key=apikey,
    webhook_base="https://my.app",                       # the public URL YOU serve
    webhook_secret=secret,                               # → webhook headers.apikey
    instance_template="myapp_{account}",                 # your naming, not ours
    webhook_path_template="/webhook/whatsapp_evo-{account}",
    groups_ignore=True)                                  # drop group messages at the provider

conn = await prov.connect("acct-42")          # → WhatsAppConnection(qrcode_base64=…, status=…)
st   = await prov.probe("acct-42")            # → WhatsAppStatus(state="open", webhook_ok=…) — reads only
st   = await prov.status("acct-42")           # → the same reading, and a heal when it is stale — WRITES
cfg  = ChannelConfig(**prov.channel_credentials("acct-42"))   # → a send-capable EvolutionChannel
```

`account` is an **opaque key you choose** — what it means (a tenant, a workspace, one user), how
its instance is named and which URL you serve are your decisions, so they arrive as templates
rather than as assumptions baked in here. The defaults are the identity mapping.

`status()` also probes the **return address**, which the connection state says nothing about: an
instance sits at `"open"` while every inbound message is delivered to a dead URL. It asks the
*provider* where it will deliver (never our own store — that held the right URL all along), and
re-points it when it is stale, but **only after proving your public URL answers** — an unguarded
heal during an outage rewrites every account's webhook to a dead address. That heal is a write on
the provider, so `status()` is not for a request that must not change anything. **`probe()` (since
0.1.5) is the same reading without the write**: a stale address comes back `webhook_ok=False,
auto_healed=False` and stays stale. Answer an HTTP `GET` with `probe()` and heal on a request that
may write (a `POST`, a scheduled sweep) with `status()`. `InMemoryWhatsAppProvisioner` is the
deterministic stub for dev/tests; it has nothing to heal, so its `probe()` is its `status()`.

## Registering a Telegram bot's webhook

`TelegramChannel` **verifies** `X-Telegram-Bot-Api-Secret-Token` on every delivery. Something has
to have **told Telegram to send one** — that is `cogno_gateway.telegram_provisioning`, the
Telegram twin of the WhatsApp half above.

```python
from cogno_gateway import TelegramWebhookRegistrar, build_telegram_registrar

reg = TelegramWebhookRegistrar(webhook_base="https://my.app")   # the public URL YOU serve
ok, why = await reg.register(token=bot_token, webhook_key="telegram-acme", secret=hook_secret)
if not ok:
    show_the_admin(why)                                          # Telegram's words, the token masked
handle = await reg.bot_username(token=bot_token)                # "@acme_bot", or ""
ok, why = await reg.unregister(token=bot_token, drop_pending=True)
if not ok:
    show_the_admin(why)
```

`webhook_key` is an **opaque key you choose**, rendered into `{webhook_base}/webhook/{key}`.
Failures come back as `(False, description)` in Telegram's own wording, with the bot token masked
— an admin click must surface the reason, never 500 and never claim "registered". A token no URL
can carry (a line break, a space, a typographic quote) is `credential_invalid`, with nothing sent.

`unregister` is the half that is easy to leave out, and its absence is silent: switching a channel
off on your side only stops *you*. Telegram keeps delivering to a URL that now 404s, retries,
climbs `pending_update_count`, and replays the whole backlog the day the channel comes back.
`drop_pending` decides what happens to the queue Telegram already holds (up to 24 h) — discard it
and a message sent during a two-minute restart is lost; keep it and a day-old "can you book me for
tomorrow at 9?" is answered as if it had just arrived. Nothing at this layer can tell the two
apart, so the caller decides. `build_telegram_registrar()` returns a real registrar when
`COGNO_PUBLIC_URL` (or `COGNO_BASE_URL`) is set and `NullTelegramRegistrar` otherwise — which
reports *why* on every call instead of being a `None` the call site must remember to branch on.

When the public address changes, every bot keeps delivering to the old one, with no error anywhere.
`cogno_gateway.telegram_webhook_sweep` is the periodic pass that puts them right: it reads each bot's
webhook, writes only the ones that point elsewhere, and touches nothing while your own address does not
answer. What runs it, and how often, is yours; run it in one place.

```python
from cogno_gateway.telegram_webhook_sweep import http_info_reader, sweep_pass

report = await sweep_pass(channels, read_info=http_info_reader(),       # channels.list_all_enabled()
                          resolve=lambda: urls.resolved_url(8080, ("COGNO_PUBLIC_URL",)),
                          fingerprint=digest)                           # how a log line names a tenant
```

## An address somebody else typed

`ChannelConfig.base_url` is often typed by a customer, and your SERVER connects to it. Unchecked,
`http://127.0.0.1:…` or a name that resolves to a private address makes the server ask its own
neighbours on the caller's behalf (SSRF). `cogno_gateway.outbound_address` is the one definition of "is
that destination public", for when the address is saved and again when it is used:

```python
from cogno_gateway.outbound_address import PUBLIC, OutboundGuard

guard = OutboundGuard(own_urls=(lambda: "https://my.app",))      # required: where YOU are published
if await guard.url_destination(typed) != PUBLIC:                 # public | internal | unresolved | invalid
    ...                                                          # refuse the save; else store the mark
Channel = guard.guarded_channel_class(EvolutionChannel, public_only=True)   # and check at every call
```

A host is never judged by how it is written (`0x7f000001`, `2130706433` and `127.1` are all 127.0.0.1):
it is resolved, and every address that comes back must be public. On any doubt the answer is a refusal.
The resolver and the rule on one address are parameters, with safe defaults. See
[`docs/HOST_INTEGRATION.md`](docs/HOST_INTEGRATION.md#7-an-address-somebody-else-typed).

## The address providers deliver to

A webhook is a promise that an address answers, and when it stops nothing reports it.
`cogno_gateway.public_url` answers two questions about that address:

```python
from cogno_gateway.public_url import PublicUrls, probe_url

urls = PublicUrls()                                  # one per process: the cache is the object's
urls.warm_cache()                                    # once, while the process starts (it blocks)
base = urls.link_base(8080, ("COGNO_PUBLIC_URL",))   # per message: never waits for the network
alive = await probe_url(base)                        # True / False / None: there was nothing to ask
```

A box reached through an ngrok tunnel changes address when the tunnel restarts, and a variable read at
boot then names a dead one. `link_base` follows the live tunnel of a local port, asked of the agent on
loopback by a background refresh, and falls back to the variables you name when there is no agent.
Ports, variables and tunnel names are yours: none is assumed. A start-up script has the same rule:

```bash
curl -s localhost:4040/api/tunnels | python -m cogno_gateway.public_url --pick 8080
```

## From the webhook to the turn

`cogno_gateway.ingress` is what a host with many tenants needs around the channels: a random key per webhook,
the registry that key opens, and the key of each conversation.

```python
import asyncio
import json

from cogno_gateway.ingress.factory import build_channel, build_registry
from cogno_gateway.ingress.ids import session_id_for
from cogno_gateway.ingress.stored import InMemoryChannelConfigStore, StoredChannelConfig
from cogno_gateway.ingress.webhook_keys import webhook_key_for_save


async def main():
    store = InMemoryChannelConfigStore()                 # your table, behind the same five methods
    key = await webhook_key_for_save(store, "acme", "web", existing=None)
    await store.upsert(StoredChannelConfig("acme", "web", json.dumps({"secret": "a-long-secret"}), key))
    registry = await build_registry(store, build=build_channel)

    # inside your route, POST /webhook/{key}:
    entry = registry.get(key)                            # None: answer 404
    body = b'{"session_id": "visitor-1", "message": "hello"}'
    if entry.channel.verify(headers={"X-Webchat-Secret": "a-long-secret"}, body=body):
        message = entry.channel.parse_inbound(json.loads(body))
        print(session_id_for(entry.tenant_id, message.channel, message.sender), message.text)


asyncio.run(main())                                      # acme:web:visitor-1 hello
```

The key is the door and the secret is the lock: a channel stored without a secret is built and rejects every
delivery, until you name its provider in `allow_unverified`. A row whose `base_url` somebody typed, as every
Evolution row has, is built only with a `guarded_class` (see *An address somebody else typed*).

Import each part by its module: `window` joins a burst of messages into one turn, `ceiling` bounds how much of
what one sender wrote is read, `deliveries` logs an accepted delivery before its background task exists,
`directory` finds the contact behind a sender. What a host passes to each is in [`docs/HOST_INTEGRATION.md`](docs/HOST_INTEGRATION.md#8-many-tenants-one-webhook-route).

## What a room remembers

`cogno_gateway.rooms` is the memory of a group chat: what was said lately, which messages were the bot's own, who
is paused and, for a room that opted in, a longer history. Every limit is yours to give, and no key is written
without an end.

```python
import asyncio

from cogno_gateway.rooms.buffer import InMemoryRoomBuffer, RoomLimits, RoomLine
from cogno_gateway.rooms.helpers import best_effort_replied_to_bot, record_bot_send
from cogno_gateway.rooms.keys import RoomKeys
from cogno_gateway.types import SendResult

keys = RoomKeys(room_prefix="room", private_prefix="dm", families=())
limits = RoomLimits(lines=12, lines_ttl_s=3600, line_chars=500, bot_ids=1000, bot_ids_ttl_s=86400,
                    offtopic_hits=3, offtopic_window_s=600, mute_ttl_s=1800, slot_chars=1000)


async def main() -> None:
    room = ("acme", "telegram", "-1001")
    buffer = InMemoryRoomBuffer(keys=keys, limits=limits)      # RedisRoomBuffer(client, ...) in production
    await buffer.append(*room, RoomLine("m1", "u1", "Ana", "what time is the class?", ts=1.0))
    await record_bot_send(buffer, *room, sent=SendResult(ok=True, message_ids=["m2"]), text="At seven.",
                          bot_label="assistant", answered="u1")
    print([f"{line.author_label}: {line.text}" for line in await buffer.recent(*room)])
    print(await best_effort_replied_to_bot(buffer, *room, stanza_id="m2"))
    print(await buffer.purge_author("acme", "u1"))             # her line, and the bot's answer to her


asyncio.run(main())
```

Inside a WhatsApp text the bot's own mention is a number. `mentions.own_mention_as_name` writes the name the members
read there, in a line on its way to a model and in what a model wrote.

`history` is the long store. It is off until the deployment and the room both turn it on, and then it keeps the text
of a room for as many days as you say. **A message somebody deletes in the chat stays in it**: nothing here hears of
the deletion. That, how long a redelivery is recognised, and what your own table needs are in
[`docs/HOST_INTEGRATION.md`](docs/HOST_INTEGRATION.md#9-what-a-room-remembers).

### Speaking in a room without being called

`cogno_gateway.rooms.live` decides whether a bot may answer a line nobody addressed to it, and stays silent whenever it
cannot tell. The switch, the ceilings and the quiet hours are yours: none has a default.

```python
import asyncio
import time
import unicodedata
from types import SimpleNamespace

from cogno_gateway import InboundMessage, SendResult
from cogno_gateway.groups.registry import Group
from cogno_gateway.rooms.buffer import InMemoryRoomBuffer, RoomLimits, RoomLine
from cogno_gateway.rooms.keys import RoomKeys
from cogno_gateway.rooms.live.brakes import Brakes, InMemoryMarks, LiveFamilies
from cogno_gateway.rooms.live.limits import LiveLimits
from cogno_gateway.rooms.live.modes import Faces
from cogno_gateway.rooms.live.portuguese import PORTUGUESE
from cogno_gateway.rooms.live.reader import LineReader
from cogno_gateway.rooms.live.turn import Unasked

families = LiveFamilies.under("room")
keys = RoomKeys(room_prefix="room", private_prefix="dm", families=families.table())
limits = LiveLimits(daily_cap=4, hourly_cap=1, interval_s=1800, min_chars=12, window_s=600, lively_lines=4,
                    lively_people=3, open_question_from_s=600, open_question_until_s=3600, spoke_s=7200,
                    team_quiet_s=900, hush_s=86400, sad_s=7200, turn_limit_s=30, cancel_grace_s=5,
                    clock_skew_s=5)


def fold(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", text.casefold()) if not unicodedata.combining(c))


async def main() -> None:
    async def faces(tenant_id: str, persona_id: str) -> Faces:
        return Faces(answering=True, asking=False)

    async def names(tenant_id: str, persona_id: str) -> "list[str]":
        return ["Guide"]

    async def run(turn, session_id):                 # your turn: the model, the room's lock, the cost
        return SimpleNamespace(reply="Às sete.", stop_reason="completed", persona_id=turn.persona_id)

    async def say(text: str) -> SendResult:          # your adapter
        print("bot:", text)
        return SendResult(ok=True, message_ids=["m2"])

    buffer = InMemoryRoomBuffer(keys=keys, limits=RoomLimits(
        lines=12, lines_ttl_s=3600, line_chars=500, bot_ids=1000, bot_ids_ttl_s=86400, offtopic_hits=3,
        offtopic_window_s=600, mute_ttl_s=1800, slot_chars=1000))
    unasked = Unasked(
        brakes=Brakes(InMemoryMarks(max_keys=10_000), keys=keys, families=families, limits=limits),
        buffer=buffer, reader=LineReader(PORTUGUESE, fold=fold, bot_words=()), faces=faces, bot_names=names,
        session_prefix=lambda tenant, channel, room: f"{tenant}:{channel}:g:{room}:", quiet_hours=None,
        history=None, row=None, repeats=lambda text, lines: False, sayable_stops=("completed",),
        known_stops=(), bot_label="guide")
    room = Group(tenant_id="acme", group_id="-1001", enabled=True, persona_id="GUIDE", daily_budget_set=True,
                 daily_budget_brl=5.0, chatty=True)

    async def arrived(message_id: str, text: str) -> None:
        msg = InboundMessage(channel="telegram", sender="-1001", conversation_id="-1001", author="u1",
                             message_id=message_id, text=text)
        line = RoomLine(message_id, "u1", "Ana", text, ts=time.time())
        given = dict(tenant_id="acme", group=room, msg=msg, line=line, enabled=True)
        await unasked.hear(**given, team=False)
        await buffer.append("acme", "telegram", "-1001", line)
        print(await unasked.speak(**given, run=run, say=say))

    await arrived("m1", "alguém sabe a que horas abre?")     # Outcome(mode='question', ...)
    await arrived("m3", "e onde fica a entrada mesmo?")      # Outcome(reason='interval', ...)
    await arrived("m4", "robô, para de se meter")            # Outcome(reason='hushed', ...)


asyncio.run(main())
```

## The rooms of a tenant, and the door of each one

The adapters say which room a message came from and who wrote it. `cogno_gateway.groups` holds what decides,
before a turn runs, whether that message may reach one: which rooms a tenant has, which are open, who may call
the bot there and how much the room may spend in a day. Three modules, imported by their path:

- `groups.registry`: `Group` (a room and its policy), `GroupStore` and its in-memory double, and the ways a room
  registers itself, always **closed**: `record_membership`, `record_room_from_message`.
- `groups.members`: who is known to be in a room, `import_members` (links the participants who are already
  contacts, reports the others masked, and creates one only when the call asks for it in full) and the name a
  room takes from its provider.
- `groups.door`: `GroupDoor` (is this room open), `author_marks_allow` and `triggered` (may this author call, did
  this message), `room_spend_allows` (the room's daily cap) and `GroupTurn`, the mark a turn of a room carries.

```python
import asyncio
from types import SimpleNamespace

from cogno_gateway import InboundMessage
from cogno_gateway.groups.door import GroupDoor, author_marks_allow, room_spend_allows, triggered
from cogno_gateway.groups.registry import InMemoryGroupStore, invalidate_doors, record_room_from_message


async def spent_today(*, tenant_id, session_prefix):
    return 1.50                                             # your ledger: what this room's sessions cost


async def main():
    store = InMemoryGroupStore()
    door = GroupDoor(store, flag=True)
    author = SimpleNamespace(allowed_personas=("GUIDE",))   # your contact
    msg = InboundMessage(channel="whatsapp", sender="room-1", conversation_id="room-1", author="reader-1",
                         text="@bot hello", mentions_bot=True)

    print(await record_room_from_message(store, "acme", msg, flag=True))        # registered, and closed
    print(await door.room("acme", "room-1"))                                    # None

    await store.update_policy("acme", "room-1", {"enabled": True, "persona_id": "GUIDE",
                                                 "daily_budget_brl": 5.0, "daily_budget_set": True})
    invalidate_doors("acme")
    room = await door.room("acme", "room-1")
    print(author_marks_allow(author, room.persona_id) and triggered(room, msg)
          and await room_spend_allows(spent_today, room, session_prefix="acme:room-1:"))        # True


asyncio.run(main())
```

Whatever is not known answers no: a store that raises shuts the door, an author nobody marked calls no persona,
a ledger that cannot answer counts as the cap reached, a cap of zero is a cap that was reached. An application
that means something else by an unmarked author or by a cap of zero says so with a named option. Each option,
and the order of the steps from the webhook to the turn, is in
[`docs/HOST_INTEGRATION.md`](docs/HOST_INTEGRATION.md#10-group-rooms-from-the-webhook-to-a-turn).

## Messages outside a turn

`cogno_gateway.relay` is for what is not the reply of a turn. A reply goes back where the message came from;
a notice, a reminder or a message to a colleague needs an address first, and an honest answer to "did it go
out?" afterwards.

```python
import asyncio
from types import SimpleNamespace

from cogno_gateway import SendResult
from cogno_gateway.relay.delivery import DeliveryState
from cogno_gateway.relay.notifier import Address, Notifier


class Printer:
    """Stands for a channel adapter: anything with a ``name`` and a ``send``."""
    name = "telegram"

    async def send(self, recipient, message):
        print(recipient, "<-", message.text)
        return SendResult(ok=True, message_ids=["1"])


class Channels:
    """The host's live channels."""
    def for_provider(self, tenant_id, provider):
        if (tenant_id, provider) == ("acme", "telegram"):
            return SimpleNamespace(tenant_id="acme", provider="telegram", channel=Printer())


async def main():
    notifier = Notifier(Channels(), is_rehearsal=None)
    sent = await notifier.to_person("acme", Address("chat-1", "telegram"), "The report is ready.")
    assert sent.state is DeliveryState.SENT
    lost = await notifier.to_person("acme", Address("chat-1", "whatsapp"), "The report is ready.")
    print(lost.state.value, lost.reason)          # not_sent no_channel


asyncio.run(main())
```

`SENT` is the only state that is true. `NOT_SENT` certainly did not arrive and may be tried again;
`UNKNOWN` may have arrived, so it is neither reported as delivered nor sent again.

Import each part by its module: `handoff` passes a conversation to a person of the team and brings it back,
`preferred` picks one channel for a person who has several, `send_ledger` keeps the agent quiet while somebody
of the team answers from their own phone, `media` serves a file behind a link. What a host passes to each, and
what it must do for a message never to reach the wrong person, is in
[`docs/HOST_INTEGRATION.md`](docs/HOST_INTEGRATION.md#11-messages-outside-a-turn).

## Install

```bash
pip install cogno-gateway          # adapters talk to providers over httpx; no web framework
pip install -e ".[dev]"            # tests (provider calls are mocked — no network)
```

## The Cogno ecosystem

`cogno-gateway` is one organ of **[Cogno](https://github.com/sudoers-ai)** — a family of
small, composable, Apache-2.0 libraries that together form a complete
conversational-agent platform. Each library owns a single concern and stays
infra-agnostic; a **host** assembles them into a running agent:

![The Cogno ecosystem](docs/assets/cogno-ecosystem.svg)

The open-source libraries are the organs; the **host is the body** that joins
them. Our reference host — `cogno-host`, with its `cogno-ui` dashboard — is the
private product layer, but it holds no special powers: everything it does rides
on the public seams documented in each library's `docs/HOST_INTEGRATION.md`, so
you can assemble a body of your own.

## Test

```bash
pytest tests/unit -q
```
