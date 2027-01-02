# Changelog

## Unreleased

### Security
- **A provider's answer has a ceiling.** No more than 32 MiB of one are read (`cogno_gateway.net.MAX_ANSWER_BYTES`, as
  they come and as they open), for no longer than 300 seconds (`MAX_ANSWER_SECONDS`). An answer is asked for in gzip
  alone, or plain when the caller asks for that, and no other coding is opened. One under the ceilings reads as it did.
  - What is not read to its end is a new error, `net.AnswerReadError`, an `httpx.RequestError`. `send` returns it as
    `SendResult(ok=False, error="AnswerReadError")`. The request went out, so the message may have arrived:
    `may_have_arrived` is true whatever the status was, and it is never sent again.
  - New log event: `answer_not_read`, with the reason, the status and how many bytes came.
- **A log line names a webhook key by its digest, and a provider's answer by its status.** `telegram_setwebhook_failed`
  and `telegram_setwebhook_error` carry `key_sha=`, the first 12 hexadecimal digits of the key's SHA-256;
  `telegram_setwebhook_failed` and `telegram_deletewebhook_failed` carry `status=`; `webhook_stale` carries
  `actual_sha=` and `expected_sha=`. A host that reads these lines by field reads the new names. What a caller is given
  is the same. `cogno_gateway.failure.key_sha` is the digest, for a host that joins lines by it.
- **A failed provider call never reports the credential it was made with.** An exception of the HTTP client
  may quote its request, so its text no longer reaches a log line, a returned field or a raised message:
  what a failure says is the exception's class and, when the provider answered, the HTTP status. One
  definition, `cogno_gateway.failure`, for every adapter and provisioner.
  - `event=send_failed` on Evolution and WhatsApp Cloud reads `sent=<n> error=<class> status=<code|none>`, as
    Telegram's already did, and their `SendResult.error` is `<status> <class>` (`502 HTTPStatusError`) or the
    class alone (`ReadTimeout`). The address families that were tried are still named there. Telegram's
    `SendResult.error` is unchanged.
  - What `fetch_media`, `EvolutionWhatsAppProvisioner` and `http_info_reader` raise keeps its class, its
    `response` and its `request`; the message is the class and the status, and no other exception is kept
    behind it (`__cause__` and `__context__` are empty).
  - An address the client cannot read is now a failed send (`SendResult(ok=False)`) and a `False` from
    `send_typing`, where some shapes of it raised.
- **A credential no request can carry is refused before there is a request.** `cogno_gateway.credential` reads
  it: a header takes printable ASCII with no space at either end, the path of a URL the characters it writes
  unchanged (and `/test`, for Telegram's test servers). Anything else, an empty one included, is
  `SendResult(ok=False, error="credential_invalid")`, `False` from `send_typing`, `(False,
  "credential_invalid")` from the Telegram registrar, and `CredentialError`, an `httpx.LocalProtocolError`,
  from the calls that raise.
- **Telegram's own words never bring the bot token back.** The reason `register` and `unregister` return and
  `SendResult.error` are given with the token masked by its value, however it is written, and by its place in a Bot
  API address.
- **A missing webhook secret is accepted only by the literal `require_secret=False`.** Any other value keeps
  the check closed, an empty text and a `0` included; `None` is still "unset", the secure default of each
  kind. `WebChannel(require_secret=…)` reads its argument the same way, and `None` there is the same as leaving
  it out: the widget is open.

### Added
- **The bot's own mention reads as the name of who speaks there.** Inside a WhatsApp text a mention is a number, and a
  model reads the bot's own as a third person. `rooms.mentions.own_mention_as_name` writes the name in its place, or
  takes the mention out when there is no name; `carries_own_mention` says whether there is one. Only a whole mention
  of one of the bot's own ids moves: another member's, an address and a link stay as they are.
  - `rooms.live.turn.Unasked` does it to what a turn wrote, before the speaker's label is taken off, with the name
    that `own_name=` answers. A name that could not be read is silence, as every other doubt there is; without
    `own_name=` the mention goes.
- **`ingress.ceiling`: how much of what one sender wrote is read.** `bounded_message` for each message, the title of a
  tapped option included, and `bounded_turn` for what one turn reads. Over the ceiling the beginning is read; under it
  the same object comes back. The host gives both numbers. New log events: `inbound_text_cut`, `turn_text_cut`, with
  the channel and the length.
- **`ingress.capabilities.was_forwarded` and `proof_is_a_header`.** The first says that the provider marked a message
  as passed on. The second, that a provider proves a delivery by a header, so that a wrong secret is refused before
  the body is read.
- **A hand-off can say in which session a contact wrote.** A `send` that has `on_thread(recipient, text, session_id)`
  is called by it for every text to the contact, with the `session_id` that `HumanRelay.start` was given; a host finds
  their channel by it when no directory holds them. The attendant's texts, a conversation opened with no session and a
  sender without `on_thread` go as before.
- **`cogno_gateway.rooms.live`: a bot that may speak in a group room without being called, and when it does not.**
  Import each module by its path. New log events in `LOGGING.md`, none with a room, a person or a text in it.
  - `turn`: `Unasked.hear` leaves the marks of every line (the team wrote, somebody asked for silence, somebody told
    sad news) and `Unasked.speak` offers one line to the room's persona. It returns an `Outcome`: the mode it spoke in,
    or one reason out of the closed `REASONS`. It never raises, and whatever cannot be read is silence. It goes on once
    with an answer to its own question, however slowly the answers come.
  - `brakes`: the interval, the caps of the day and of the hour and the marks of a room, by tenant, channel and room,
    over Redis or in one bounded process. Every count is written together with its end, and of two turns that thought
    at the same time one speaks. A request to stop that the store did not take is offered to it again, for what is
    left, once it answers.
  - `modes` and `reader`: is there a reason to speak, and what a line says, by closed lists and no model. `words` is the
    shape of a language and `portuguese` the one that ships.
  - `limits`: every ceiling, none with a default.
- **`rooms.history.read_room_history`: `room_history` for a caller that must know that the store failed.** It raises
  what `room_history` answers with `[]`.
- **Telegram fills `InboundMessage.reply_to_message_id` and `mentioned_ids` in a group.** The first is the message a
  line answers, whoever wrote it; the second the ids of the other people a `text_mention` marks, who have no
  `@username`. Both were empty on this channel, so a host that reads them now acts on a Telegram room too.
- **`cogno_gateway.relay`: messages to people who did not just write, and the people who answer in the
  agent's place.** Imported by its path (`from cogno_gateway.relay.handoff import HumanRelay`); no new
  dependency, and what loosens a rule is an option with a name.
  - `delivery`: what became of a send, in four answers: sent, rehearsed, not sent, or unknown. Only the
    first is true. `may_have_arrived` reads what a channel returned or raised, and an answer in no list is a
    doubt. So is a connection that broke after the request, whatever else the answer says.
  - `notifier.Notifier`: a notice, a file, a clip or a poll to a person or a room. It needs an `Address` the
    caller resolved and refuses one with no provider, a channel key that is gone, and a channel of another
    company or family. `prepare`, `on_sent`, `on_usage`, `on_told` and `keep_note` are the host's, and none
    of them can cost a message that already left.
  - `preferred.PreferredChannel`: one person on several channels. The other channel is tried only when the
    first certainly delivered nothing; a doubt is named in the result and is the only channel tried again.
  - `handoff.HumanRelay`: a conversation goes to a person and comes back. One conversation per attendant, a
    queue, a reminder and two clocks, over a `HandoffStore` whose steps are atomic. A conversation begins only
    when the channel ACCEPTED the notice to the attendant: until then what the contact writes is kept, and a
    notice in doubt is said again. `relay` has to be told when a message ARRIVED: what an attendant wrote
    before that notice is carried nowhere (`late`), and nobody ends a conversation while its notice may be on
    its way. Nobody attends one conversation and is the contact of another. The words are the host's
    (`wording.Wording`), and so are the roles, the commands and the times.
  - `send_ledger.SendLedger`: somebody of the team answers from their own phone, and the agent waits. Every
    reading of the store has a third answer for a store that is down, and `agent_may_answer` makes the host say
    what the agent does then (`when_unknown=`, with no default). Redis from 2.6.12 on, and not a cluster.
  - `records` and `media`: a contact passed to the sales team, taken once; and a file behind a link that
    serves it for a while and a number of times.
  - New log events: `notice_sent`, `notice_rehearsed`, `notice_not_sent`, `notice_hook_failed`,
    `preferred_channel_read_failed`, `preferred_channel_down`, `relay_role_refused`, `relay_send_failed`,
    `relay_hook_failed`, `relay_lines_not_carried`, `relay_late_refused`, `relay_command_not_carried`,
    `relay_repeat_dropped`, `relay_reminder_sent`, `ledger_store_failed`, `ledger_not_recording`. None carries
    a word of a message, a name, an address or a person's id in clear.
- **`cogno_gateway.groups`: the rooms of a tenant and the door a group message passes.** Three modules,
  imported by their path. A tenant, a room or an author said as a number is the same one as its text.
  - `groups.registry`: `Group`, a room and its policy, whose defaults are a room that answers nobody;
    `GroupStore` and `InMemoryGroupStore`, whose `upsert` keeps the `provider` a room was registered with and
    raises `ValueError` when another is given; `record_membership` and `record_room_from_message`, by which a room
    registers itself, closed; `read_bot_privacy` and `read_bot_lid`, asked once beside the registration, with an
    end to the wait and an answer that is never guessed; `wa_same_number`, tolerant of the Brazilian ninth digit.
    The title somebody gave the room is not kept as its name unless `name_from_title` says how.
  - `groups.members`: `import_members` links a room's participants who are already contacts and reports the
    others masked. It writes only with `apply`, and creates a contact only with `register`, a `GuestBirth` rule,
    a persona in the room, a `register_limit` (or `unlimited_registrations`) and the bot recognised among the
    participants (`ImportReport.bot_seen`, or `register_without_seeing_the_bot`). It does not create again, or
    replace, a contact kept under any spelling of the same id, blocked or not, unless `register_over_a_contact`
    says so. `known_room_members`, `only_those_there_now` and `record_group_name_from_subject` complete it.
  - `groups.door`: `GroupDoor` reads the open rooms through the store, for `cache_s` seconds (zero unless given),
    and what it read while the rooms were being written is never held; `room_spend_allows` compares a room's
    daily cap with what its sessions spent, and whatever cannot be read counts as the cap reached;
    `author_marks_allow`; `triggered`, which is `False` for a message another bot wrote; `is_admin_class`, which
    reads a catalogue entry that is an object or a mapping; `GroupTurn`, in which a turn that does not say a
    member called it has the room's writes off, and `spend_share`, the part of the cap such a turn stops at.
  - New log events: `group_membership_failed`, `group_room_register_failed`, `group_member_link_failed`,
    `group_member_create_failed`, `group_members_imported`, `known_room_members_read_failed`,
    `imported_members_left_out`, `group_door_store_failed`, `group_door_flag_failed`,
    `group_budget_unreadable`. None carries a room, a person, a tenant or an amount.
- **`cogno_gateway.rooms`: a room's short memory, and what a bot may do in it.** Imported by its path
  (`from cogno_gateway.rooms.buffer import RoomLine`); no limit and no retention has a default.
  - `keys` builds every key of a room and answers what a purge may delete. The tenant and the room are required
    everywhere; an id is encoded, always, so that no separator or pattern inside it can name somebody else's key;
    and every other family a host writes must be declared for the purges to reach it.
  - `buffer`: the last lines of a room, once per message, the bot's own message ids, the off-topic counter, the
    pause and one-shot values, in memory or over Redis (6.2 or later, not Cluster). Each key is written together
    with its TTL. Purges by person, room and tenant. A redelivery is recognised for `lines_ttl_s` from the first
    delivery.
  - `history`: the opt-in long store, by tenant, channel and room. Text is masked before it is cut, and a purge
    that fails says so. A message deleted in the chat is not removed from it by the package.
  - `offtopic` pauses whoever keeps leaving the subject, and says "not known" when the store does not answer.
    `mentions` decides who a message may mark and places the mark; a name of two members marks neither.
  - `helpers` and `lock` are the doors a turn uses, and none of them costs the turn.
  - New log events: `group_room_buffer_failed`, `group_room_digest_failed`, `group_room_lock_timeout`,
    `group_room_busy_record_failed`, `group_offtopic_store_failed`, `group_author_muted`,
    `private_author_muted`, `group_history_write_failed`, `group_history_read_failed`,
    `group_history_expired`. None carries a room, a person, a tenant or a piece of text.
- **`cogno_gateway.ingress`: everything between a webhook's door and the turn it starts.** Imported by its
  path (`from cogno_gateway.ingress.factory import build_channel`); every module is safe by default, and what
  relaxes a check is an option with a name.
  - `ids`: the key of a conversation, `tenant:channel:sender`, and of a member of a room. A part that could
    make one person's key equal to another's (a blank one, a separator, a web visitor who calls itself
    `g:<room>:<somebody>`, a WhatsApp id that is not clearly one contact) is refused with `AmbiguousId`. One
    number with its country code has one key, whatever its punctuation and whatever device sent it. A number
    and the opaque id that hides it are two ids and two keys, and so are a Brazilian number with and without
    the ninth digit. The space around an id is not of the id, on any channel.
  - `webhook_keys`, `registry`, `stored`: random keys, compared in constant time, that belong to one tenant.
    A blank key opens nothing, and a key that two channels claim opens for neither, whatever the order they
    were read in. Two spellings of one provider that differ by case are one channel. `ChannelRegistry.left_out`
    says which enabled channels are not live, and `for_provider` sends nothing for a contact of one of them on the
    only channel the tenant has left.
  - `factory`: from a stored row to a live channel. With no secret the channel rejects every delivery, and so does
    one whose secret is only characters no screen shows, whatever `allow_unverified` says. A token of those is no
    token, and a channel that needs one is not built. An address typed into a row is called only through the guard
    the host passes; the error for credentials that cannot be read holds nothing of them, in its text or in the
    package's frames of its traceback; one bad row never stops the others. `sync_channel` puts a saved, disabled or
    re-keyed channel into effect at once.
  - `deliveries`: an accepted delivery is logged and counted before its background task exists. A message id is
    logged as a digest.
  - `window`: messages sent in a burst become one turn, bounded in time and, if the host says so, in number.
    `out["parts"]` says which words came in which message. `typing_keepalive` keeps the "typing…" indicator on for the
    length of the turn.
  - `directory`, `votes`, `capabilities`: who a sender is, which options a vote names, and what each channel
    can do. An option counts once per voter.
  - New log events: `inbound_accepted`, `inbound_window_slow_close`, `inbound_window_aborted`,
    `channel_provider_ambiguous`, `channel_secret_missing`, `group_bot_handle_missing`,
    `channel_build_failed`, `channel_unknown_provider`, `channel_row_skipped`,
    `webhook_key_claimed_twice`. None carries a webhook key, a secret, an address or a person's id in clear.
- **`cogno_gateway.whatsapp_export`: read an exported WhatsApp conversation.**
  `read_export(data, tz, date_order="")` takes the bytes of the `.txt`, or of the `.zip` that holds
  it, and returns an `Export`: each message a person wrote (`ExportLine`: its place, the name the
  file gives, the timestamp, the words) and the counts of what is not words (notices, omitted files,
  deleted messages). Android and iPhone, in English and Portuguese, 24 hours or AM/PM.
  - **Day and month are decided once, by the whole file.** A file that does not settle the order is
    refused with `date_order_unknown` and takes the answer of whoever sent it in `date_order`.
  - A header that goes back in time is not a message: its lines are left out and counted. One that
    fits the order cannot be told from a real one.
  - The file is untrusted: ceilings on bytes, lines and messages, nothing extracted to disk, and a
    refusal is `ExportRefused` with a closed `code` and never a word of the file.
- **`cogno_gateway.turn_reactions`: one standing vote per (turn, member).** `TurnReactionStore` is the
  contract and `InMemoryTurnReactionStore` its double for development and tests. A second reaction of
  the same member replaces the first; a reactor with no id records nothing.
- **`cogno_gateway.polls`: a poll that was sent and the votes on it.** `PollStore` finds a poll by the
  provider's message id or poll id and keeps one vote per member; `InMemoryPollStore` is its double.
  `tally` is the one count: a vote that was not read goes to `unread` and never to an option as a `0`,
  a vote taken back goes to `retracted`, and an option nobody chose is a real `0`.
- **`cogno_gateway.media_carry`: the photo sent just before the question.** `GroupMediaCarry`
  keeps the last image or document a member dropped in a room without calling the bot, in memory only,
  for `ttl_s` (two minutes by default), scoped to that author in that room, and hands it over once.
- **`cogno_gateway.public_url`: the address providers deliver to, live and proved.** `PublicUrls`
  follows the tunnel of a local port (the ngrok agent's own API, on loopback) and falls back to the
  variables the caller names. The readers that run per message read a cache and never wait for the
  network. `probe_url` asks an address for its `/health` and has three answers: `None` is "there was
  nothing to ask". `python -m cogno_gateway.public_url --pick PORT` gives a script the same rule. New
  log event: `public_url_unreachable`.
- **`cogno_gateway.telegram_webhook_sweep`: point every Telegram bot back at the live address.**
  `sweep_pass` reads each bot's webhook and registers again only the ones that point elsewhere, through
  the same registrar that connected them. Nothing is read or written while the deployment's own address
  does not answer, and one bot that fails never stops the others. New log events:
  `telegram_webhook_heal` and `telegram_webhook_sweep_swept`, with no token in either.
  `telegram_provisioning.telegram_webhook_url` is the one spelling of a bot's delivery address.
- **`cogno_gateway.outbound_address`: is an address somebody typed a public one?** `OutboundGuard` answers
  `public`, `internal`, `unresolved` or `invalid` for a URL or a host, and only the first lets a call go
  out. The host is resolved, never read, so a decimal, octal or hexadecimal spelling of an internal
  address is that address; an IPv6 address that carries an IPv4 one is judged as it; an address of this
  machine and a name this deployment is published on (`own_urls`, required) are refused.
  Whatever is not known is refused: a lookup that fails or answers nothing, an answer nobody can read, a
  rule or a reader that raises. The name looked up is the one the client connects to, byte for byte.
  `guarded_channel_class` checks a WhatsApp adapter's `base_url` before every call, `public_transport`
  checks the literal address at the moment of connecting, `marked_host_is_internal` is the same question
  for a mail server (`allow_unresolved=True` leaves a name with no address to the client), and
  `address_fields` finds the entries of a stored configuration that name an address. New log event:
  `outbound_address_refused`.
- **An animation that plays by itself**, from bytes or from an address: `AnimationRef`, a `MediaRef`
  with the file in `data` or its address in `url`, placed in `OutboundMessage.media`. The type is
  the mark: a GIF in a plain `MediaRef` is still a document, and `MediaRef` itself is unchanged.
  - **WhatsApp** (Evolution): `sendSticker`, an animated sticker, which has no caption. An address
    must end in `.gif` or `.webp`. Bytes must already be an animated WebP and go in base64 with
    `notConvertSticker`: Evolution 2.3.7 recognizes an animation only by the text of an address, so
    it would flatten base64 GIF bytes to a still picture. Its `sendMedia` clears the GIF flag of a
    video, hence the sticker.
  - **Telegram**: `sendAnimation`, a GIF or an MP4, with its caption; bytes are uploaded.
  - **A channel that cannot play the item refuses the whole message** with
    `error="animation_unsupported"` (`ANIMATION_UNSUPPORTED`) before any call: the Cloud API and web
    adapters always, the other two for a format they would not animate. `animation_kind` tells a
    host the format of an item beforehand.

### Fixed
- **A message is not sent again once its answer has begun.** On every channel an answer that is not read to its end is
  an `AnswerReadError` (`reason=cut` in the line): one request is made, and the message may have arrived. With no answer
  at all Telegram tries once more, as before, and a `GET` keeps the HTTP client's own error.
- **A document sent through Evolution carries its file name.** The `sendMedia` body of a document now
  has a `fileName`, from `MediaRef.filename`. Without one, Evolution 2.3.7 named the file after a
  fragment of the media URL and, since it reads the type from the name's extension, delivered it with
  an invalid MIME type. An empty name gets a default for the type (`documento.pdf`), and a name with
  no extension gets the one of its MIME. The name is cleaned first: no path, no control characters,
  no spaces or dots at its edges, at most 120 characters with the extension kept. The body of an
  IMAGE is unchanged, byte for byte.
- **The name of a received document reaches `MediaRef.filename` on Evolution**, in both
  `parse_inbound` and `parse_own_message`; it was dropped. Absent or malformed, it is `""`.
- **A document sent to Telegram carries its caption**, as a photo already did; it was dropped.
- **An id that is not a phone no longer matches the phone whose digits it contains.**
  `groups.registry.wa_same_number` and `wa_number_forms` read an id as the key of a conversation does
  (`ingress.ids.normalize_whatsapp_id`): `crm-<digits>`, `tel:<digits>`, the Cloud API's `US.<id>` (its letters
  by case), a negative room id, two numbers in one text and a number with an extension or a word beside it
  equal only themselves. An agent and a linked device are no part of who a phone or a `@lid` is
  (`<number>_1:12@s.whatsapp.net` is the number). The Brazilian ninth digit is forgiven as before. A device with
  no phone address around it is forgiven right after the digits of a number and up to three digits long
  (`<number>:12`, `+<number>:12`, `<number>:12@c.us`); it was dropped from any text. The package stores none of
  these answers; a host that kept what `wa_number_forms` said of one of these ids reads it again.

### Changed

- **A release is published only after the unit suite passes on it**, and only from a tag that is the version
  in `pyproject.toml`. A manual run of the workflow is started on the tag, too.

## 0.1.28 — 2026-12-17

### Added
- **Members OTHER than this bot joining a group**, as one new `MessageKind.GROUP_JOIN` message
  (`InboundMessage.group_join`), normalized across both channels that report it. A host can now
  learn who entered a room — to greet the newcomers of the day, say — without sending anything.
  - **The event.** `group_join` is a `GroupJoin` whose `members` is a non-empty tuple of
    `JoinedMember(user_id, name)`, in the order the provider listed them (a batch add is ONE
    event). `user_id` is the member's id at the provider (the same value a channel's `author`
    carries); `name` is the DISPLAY name when the provider delivers it, the one piece of
    third-party text the event holds — offered only so a host MAY greet by name, never a log value
    and never a route. `sender` and `conversation_id` are the room; `author` is empty (who added
    them is not carried) and no `raw` is attached. Both types are exported from the package root.
  - **Telegram** (behind the same `accept_groups` switch, since 0.1.4): a `chat_member` transition
    from absent INTO the room — the one shape that reports an INVITE-LINK join, delivered only to
    an administrator bot once the webhook subscribes — and a `new_chat_members` service message
    naming people. `name` folds `first_name`+`last_name`, else the `@username`. The bot's own
    arrival stays a `MEMBERSHIP`, excluded by its known id/handle. Only a real transition into the
    room is a join: a promotion, a demotion, a leave, and a re-delivery whose old and new status
    are both "in" are not.
  - **WhatsApp** (Evolution, same switch): `group-participants.update` with `action == "add"`;
    `remove`/`promote`/`demote` are not a join. The event carries no display name, so `name` is
    always `""`. A participant arrives as a bare JID string (kept as-is) or, in this server
    version, as an object (`{"id": "<lid>@lid", "phoneNumber": "<phone>@s.whatsapp.net", …}`); an
    object yields the first of `phoneNumber`/`id` that is a phone JID (the same normalization the
    group author passes), never its `repr`, and a `@lid`-only object drops. The pure parser cannot
    know the bot's own JID (the same limit as `mentions_bot`), so every added member is surfaced by
    their phone JID and the host drops its own id by its own phone number, not the `@lid`.
  - **`_ALLOWED_UPDATES` gains `chat_member`** and **`EVOLUTION_WEBHOOK_EVENTS` gains
    `GROUP_PARTICIPANTS_UPDATE`.** A bot/instance registered before 0.1.28 keeps its old
    subscription until its webhook is registered again (`setWebhook` / `webhook/set` REPLACE the
    record); until then a WhatsApp join, and a Telegram invite-link join, do not reach it (a
    Telegram add BY A MEMBER still arrives as a service message regardless).
  - **Additive and compatible.** `group_join` is a reserved keyword-only field, `None` and hidden
    from `repr` on every ordinary message, so a 1:1 message is unchanged byte for byte; a host that
    does not handle the new kind is unaffected. The one behaviour change: a Telegram
    `new_chat_members` naming people OTHER than the bot, which parsed to kind `UNKNOWN` before, is
    now a `GROUP_JOIN` (a message a non-handling host dropped either way).

## 0.1.27 — 2026-12-17

### Added
- **Pacing a long PRIVATE reply's chunks** (`cogno_gateway.pacing`, `ChunkPacing`). A reply too
  long for one message is split into chunks (`split_message`); until now every chunk left at once.
  A host can now ask for a short human pause BETWEEN chunks, with the "typing…" indicator showing
  during it, so a multi-part reply reads as if it were being written rather than pasted. The first
  chunk still leaves immediately; each later chunk is preceded by a pause in
  `[min_seconds, max_seconds]` scaled by that chunk's size, and the pauses are bounded — their sum
  never exceeds `total_budget_seconds`, so a many-part reply can never stall the turn.
  - **OFF by default, byte-for-byte the old behaviour.** A host opts in per channel with
    `ChannelConfig(chunk_pacing=ChunkPacing(enabled=True, min_seconds=2.0, max_seconds=3.0,
    total_budget_seconds=10.0))`. `ChunkPacing` is exported from the package root.
  - **PRIVATE conversations only.** A group send is never paced — the channel reads "group" from
    the recipient (`TelegramChannel`: a non-positive-integer chat id; `EvolutionChannel`: a
    `@g.us` JID). Only the channels that can show typing honour it (`TelegramChannel`,
    `EvolutionChannel`); `WhatsAppCloudChannel` and `WebChannel` have no typing surface and are
    unaffected.
  - **`OutboundMessage.pace`** (default `True`) — a single message opts out with `pace=False` and
    leaves all at once even when pacing is on, so a host keeps per-message control of
    "conversation vs. alert" (a notification, a reminder, a one-time code). Additive and defaulted.
  - Order is preserved by construction: the driver `await`s each pause and each send in sequence,
    so a second message a host sends after this one (for example a text that follows a voice note)
    can never overtake a chunk still waiting on its pause. A `send_typing` failure never matters —
    it is best-effort and the send proceeds. Polls, button menus and list menus are structured
    sends and are not paced.

## 0.1.26 — 2026-12-15

### Added
- **`Reaction.author`** — the author key a reaction repeats to react inside a **group**. A WhatsApp
  group reaction key must carry the author of the message being reacted to
  (Evolution/Baileys `key.participant`); a 1:1 reaction and every other channel do not. The field
  is additive and defaulted (`""`), so an existing `Reaction` constructs and compares as before
  (its repr/asdict gains `author=''`), and `EvolutionChannel.send` adds `key.participant` to the `sendReaction` body
  **only** when the host filled it. Without it a room reaction names no one and Baileys cannot match
  the message to react to.
- **`InboundMessage.author_raw`** — the author's address EXACTLY as the message carried it
  (Evolution `key.participant`, usually `<lid>@lid`). A reaction/quote key must repeat the original
  message's key as it arrived, so this is the value a host passes to `Reaction.author`. It does NOT
  route and is NEVER an identity (that is `author`, the phone JID) nor a log value. Additive,
  defaulted (`""`), reserved like the other group fields (hidden from `repr` at its default).

## 0.1.25 — 2026-12-15

### Added
- **`EvolutionChannel.parse_own_message(payload) -> Optional[OwnMessage]`**, the sibling of
  `parse_inbound` for a `messages.upsert` with `key.fromMe`. Evolution links Baileys with
  `emitOwnEvents: false`, so the library's own API sends never echo back as events — a `fromMe`
  upsert therefore always comes from a person at another device (a phone, WhatsApp Web, a linked
  tool), never from this library. `parse_inbound` keeps returning `None` for `fromMe` (its pinned
  test stays true); this new door reads exactly what that one refuses, and surfaces only the kinds
  that mean a person is answering a 1:1 conversation. It returns `None` for a group, a status
  broadcast, a reaction, an edit/delete (`protocolMessage`) and a poll vote; a `@lid` 1:1 chat is
  kept for the host to resolve. The new `OwnMessage` type carries the conversation (`sender`), the
  `message_id`, the `kind`, the `text`/`media`, and a `source` (the provider's device guess by id
  format) that exists for a host to log and is never a decision. Both are exported from the package
  root. The parser is pure and silent (no log, no I/O, no clock).
- **`OwnMessage.timestamp`** — the send time as whole UNIX **seconds** (`messageTimestamp`), `0`
  when the provider did not send it or it was unreadable. Additive and defaulted. The unit lets a
  host ignore an old reply the provider re-delivers on reconnect (Evolution hands back the
  messages that arrived while the instance was disconnected) and fall back to the arrival time when
  it is `0`.

### Fixed (within 0.1.25, before release)
- **`parse_own_message` never raises on a malformed `fromMe` upsert.** Every field is read
  defensively (`payload`, `data`, `key`, `message` and the media sub-object are type-checked, and
  the string fields read through a helper), so a shapeless re-delivered webhook yields `None` or an
  `OwnMessage` with string fields, never an exception — the provider re-posts a `5xx` up to ten
  times.
- **`parse_own_message` returns `None` for chats that are not a 1:1 a person answered.** Only a
  chat addressed by `@s.whatsapp.net` or `@lid` is kept; a broadcast list (`@broadcast`), a channel
  (`@newsletter`), a jid with no routable server, and a **note to self** (the chat equals the
  account's own number carried in the envelope `sender`) now return `None`.
- **An empty or `"unknown"` `messageType`** (a `messageContextInfo`-only upsert, with nothing a
  person said) returns `None` rather than surfacing as `UNKNOWN`. Other real content a person can
  send — a created poll included — still surfaces as `UNKNOWN`.
- **`messageTimestamp` reading never raises on a hostile value.** A non-finite float
  (`Infinity`/`NaN`) and a digit-but-not-decimal string (e.g. a superscript `"²"`) used to throw
  from `int(...)`; both now read as `0` ("no time given"), keeping the no-raise guarantee above.

## 0.1.24 — 2026-12-10

### Added
- **The inbound-delivery dedup key now lives here: `dedup_key(tenant_id, channel, message_id, *,
  sender="", variant="")`.** A provider re-delivers a webhook on a timeout or a non-2xx, so the
  same logical message can arrive twice; `dedup_key` builds the stable string a host pairs with an
  idempotency store (`cogno-sync`) to run the turn only once. It is pure string composition — no
  state, no I/O, no clock. The key carries both `tenant_id` and `channel` (provider ids are unique
  per provider, not globally), the `sender` (some providers number messages per chat, so two
  contacts' first messages share an id), and an optional `variant` (a button tap can report the id
  of the bot's own message, so taps on one card collide). An empty `message_id` returns `""` —
  "not deduplicable", process it. **The key is persisted, so its byte-for-byte shape is a
  compatibility contract**: `tests/unit/test_dedup.py` pins it with golden vectors, and a change
  would read every in-flight delivery as new across a restart. Exported from the package root.

## 0.1.23 — 2026-12-09

### Fixed
- **The WhatsApp "typing…" indicator now actually shows.** `EvolutionChannel.send_typing`
  posted `/chat/sendPresence` with only `{number, presence}`, but the provider's `sendPresence`
  schema requires a `delay` (ms); the request was rejected `400` and no indicator appeared. The
  call now sends the required `delay` (`_TYPING_PRESENCE_DELAY_MS = 4000`), chosen to stay below
  the read timeout (`_TYPING_TIMEOUT_SECONDS = 5.0`) with a round-trip margin so a healthy call
  returns before it read-times-out.
- **A rejected typing presence is no longer silent.** A `4xx`/`5xx` response was reported as
  `False` with no log line (only a transport exception logged), so a host keepalive could stop
  with no trace. `send_typing` now logs `event=typing_failed status=<int>` on any response
  `>= 400` and returns `False`. The line carries only the integer status — never the body, the
  number, or any third-party text. The existing transport-failure log (`error=<class>`) is
  unchanged. See `LOGGING.md`.

## 0.1.22 — 2026-12-09

### Added
- **A channel can now show the "typing…" indicator: `Channel.send_typing(recipient, *,
  recording=False)`.** It is the outbound twin of inbound presence (`parse_presence`):
  best-effort and ephemeral — one provider call, no retry, a short timeout — and it returns a
  `bool` rather than a `SendResult`, never raises, and carries no message id. `TelegramChannel`
  sends `sendChatAction` (`typing`, or `record_voice` with `recording=True`) and
  `EvolutionChannel` sends `/chat/sendPresence` (`composing`, or `recording`), each returning
  `True`; `WhatsAppCloudChannel` and `WebChannel` have no typing surface and are no-ops returning
  `False` without a call. A transport failure is swallowed and reported as `False` (logged
  `event=typing_failed`, the exception class only) — a typing indicator must never break the turn
  running behind it. The provider expires the indicator after a few seconds, so a host keeps it up
  by looping the call for the length of a turn and reads a `False` as "this channel can't; stop
  looping". See `docs/HOST_INTEGRATION.md` § *The "typing…" indicator*.

## 0.1.21 — 2026-12-09

### Fixed
- **An Evolution instance created for a host that accepts WhatsApp groups now hears them.**
  `EvolutionWhatsAppProvisioner` wrote `groupsIgnore: true` at `/instance/create`
  unconditionally, and Evolution drops `@g.us` traffic before any webhook fires: after a forced
  re-create, a host with group reception on went silent in every group with no error anywhere.
  The provisioner takes `groups_ignore` (default `True`, the previous behaviour) and writes it at
  `/instance/create`; a host that turns group reception on (`ChannelConfig.accept_groups`) passes
  `False`.

## 0.1.20 — 2026-12-09

### Fixed
- **A Telegram video now arrives as `MessageKind.VIDEO`.** `TelegramChannel` parsed text, voice,
  audio, photo and document, and every video fell through to `UNKNOWN`, which a host has no way
  to answer. A `video`, a round video message (`video_note`) and a GIF (`animation`) now parse
  as `VIDEO`, the same shape as a photo or document: `media.ref` is the `file_id` (fetch it with
  `fetch_media`), `media.mime` is the provider's `mime_type` or `video/mp4` when it sends none
  (a `video_note` never does), `media.filename` is the `file_name` when there is one, and the
  caption is the `text`. An `animation` is read BEFORE `document`, because Telegram also sets
  `document` on it for backward compatibility; it no longer arrives as a file. In an accepted
  group a video carries the group fields like any other message. No other kind changes.

## 0.1.19 — 2026-12-01

### Changed
- **A message may now @-mention up to five members.** `MAX_MENTIONS` rises from 3 to 5; a
  `mentions` list longer than the ceiling still raises `ValueError` before any HTTP, on every
  channel's `send` (and it still guards the poll path). Nothing else about how a mention is
  composed or delivered changes.

## 0.1.18 — 2026-11-25

### Added
- **`TelegramChannel` sends the Telegram mention.** With `OutboundMessage.mentions`, each member
  becomes a `text_mention` entity on `sendMessage`, placed over that member's token (which on Telegram
  is the plain `label`) and carrying their numeric `user.id` — which is how Telegram pings a member
  who has no public `@username`. The entity `offset` and `length` are in **UTF-16 code units**
  (Telegram's unit), so an emoji before or inside a name — a surrogate pair — counts as two and every
  following entity still lines up. Entities ride only on the chunk whose text holds the token.
- **No `parse_mode`, no collision.** This gateway sends the body literally (no `parse_mode` on
  `sendMessage`), so the `text_mention` entities are the only parse surface; the text is unchanged.
- **The same net as WhatsApp.** A `mentions` longer than `MAX_MENTIONS` (3) raises `ValueError` before
  any HTTP (it also guards the poll path). A mention whose token the host left out of the final text
  gets no entity and is logged `event=mention_token_absent`, carrying no id; a `user_id` that is not a
  Telegram numeric id yields no entity. A reply with no mentions is byte for byte what it was.

### Changed
- **`mention_token` for Telegram is unchanged (the plain `label`)**, but Telegram is no longer a
  "cannot notify" channel: the notification now rides in the `text_mention` entity, not the token. The
  WhatsApp Cloud API (no groups) and the web widget still ignore `mentions` and log
  `event=mentions_unsupported`.

## 0.1.17 — 2026-11-24

### Added
- **A group reply can @-mention its members.** `OutboundMessage.mentions` is a list of `Mention`
  (`user_id`, `label`) — the host composes it (never the model). `user_id` is the member's id at the
  provider (a WhatsApp phone JID `<digits>@s.whatsapp.net` or LID `<digits>@lid`, a Telegram numeric
  id); `label` is the display name a channel shows when it cannot notify. At most `MAX_MENTIONS` (3)
  ride on one message.
- **`Channel.mention_token(user_id, label)` is the single definition of how a mention APPEARS in a
  channel's text**, so a host composes the reply with it and never writes an `@` by hand. On
  `EvolutionChannel` a mentionable id yields `"@" + <digits>` (WhatsApp renders it on each phone as
  the contact's own name); every other channel returns the plain `label` (the shared no-notify rule).
- **`EvolutionChannel` sends the WhatsApp mention.** With `OutboundMessage.mentions`, `sendText`
  carries `"mentioned": [<ids>]` — and ONLY on the chunk whose text holds the tokens. It never sends
  `mentionsEveryOne`. A `mentions` longer than `MAX_MENTIONS` raises `ValueError` before any HTTP (the
  net; the host never asks for it). A mentionable id whose token the host left out of the text is
  dropped from `mentioned` and logged `event=mention_token_absent`, carrying no id.
- **A LID is never mentioned on Evolution.** This Evolution/Baileys version does not reliably carry a
  LID through an outbound mention, so a `<digits>@lid` `user_id` falls back to the plain `label` (no
  `@`) and is left out of `mentioned`. A host mentions a member by the PHONE JID the parser exposes as
  a group message's `author` (`key.participantAlt`).
- **Every other channel ignores `mentions` and logs `event=mentions_unsupported`** (no id): Telegram
  (until a later piece grows group mentions), the WhatsApp Cloud API (no groups), and the web widget
  send the text exactly as before.

## 0.1.16 — 2026-11-18

### Added
- **Telegram now READS a poll vote.** `TelegramChannel.parse_inbound` turns a `poll_answer` update
  into an `InboundMessage` with `kind=POLL_VOTE` and a `PollVote` — the same type a WhatsApp vote
  produces — so a host handles a vote on either channel the same way. The mapping follows what
  Telegram carries, and only that: `poll_answer.poll_id` → `PollVote.poll_id` (Telegram names a poll
  by this id, not by a message, so `poll_message_id` stays `""` — no message id is invented);
  `poll_answer.user.id` → the inbound's `sender` (the voter, as every Telegram inbound carries the
  user id); and `poll_answer.option_ids` → the new `PollVote.option_ids`, the chosen option
  **indices** as a tuple of ints, **order preserved**, so a host can tell one vote from a later
  re-vote. A **present, empty** `option_ids` is a **retraction** (an explicit withdrawal, a real
  state Telegram reports distinctly) → `retracted=True` with `option_ids=None`. An **absent** or
  non-list `option_ids`, or **any** non-index entry, makes the **whole** vote unread
  (`option_ids=None`, `retracted=False`) — never a retraction and never a partial read. A
  `poll_answer` without a voter `user.id` is malformed and dropped (`None`). No poll id or option
  index reaches a log line, and no new `event=` is emitted.
- **`PollVote.option_ids`** (additive, keyword-only, `None` by default and excluded from `repr`)
  carries the Telegram option indices. It is kept **separate from `PollVote.selected`**, which
  stays the WhatsApp option **names** and is `None` on a Telegram vote: one field never carries the
  other's meaning, so an option literally named `"1"` can never be confused with the index `1`. A
  WhatsApp `PollVote` (0.1.14) is unchanged — `option_ids` defaults to `None` and never appears in
  its `repr`.
- **The webhook now subscribes to `poll_answer`.** `telegram_provisioning._ALLOWED_UPDATES` gains
  `"poll_answer"`; Telegram never delivers a vote unless the webhook asks for it. A bot registered
  before this release keeps its old subscription until its webhook is registered again.

## 0.1.15 — 2026-11-18

### Added
- **Telegram now SENDS a poll, natively and NON-ANONYMOUS.** `TelegramChannel.send`, given an
  `OutboundMessage.poll`, calls `POST /bot<token>/sendPoll` with
  `{chat_id, question, options, is_anonymous: false, allows_multiple_answers: <Poll.multiple>}`
  instead of refusing with `poll_unsupported`. The poll is **non-anonymous** on purpose: Telegram's
  `poll_answer` update carries the voter only for a non-anonymous poll, and this channel exists to
  route a vote back to a turn. Any `text` on the message goes out **first, then the poll, as on
  WhatsApp** (the same plain-reply path — buttons and media do not ride with a poll), so a host that
  builds one `OutboundMessage` (an introduction plus the poll) for every channel never loses the
  introduction on Telegram; if the text send fails, the poll is not sent and the error returns.
  `SendResult.message_ids` carries the text ids then the poll's, in order.
- **`SendResult.poll_id`** (additive, defaults to `""`) carries the created poll's id, read from
  the `sendPoll` reply's `result.poll.id`. Telegram's `poll_answer` names a poll by this id, not by
  the creating message, so a host stores it to tie a later vote to the poll it answers. It stays
  `""` on every other send, WhatsApp polls included (WhatsApp carries no such id — a vote there is
  keyed by the creating message id).
- **The options go as a JSON array of strings, capped at ten.** This channel targets **Bot API
  7.0** (the version that added `setMessageReaction` and `reply_parameters`, both already in use;
  nothing here uses a newer feature), whose `sendPoll` documents `options` as "a list of 2-10
  answer options" of strings — the `InputPollOption` object form only arrived in Bot API 7.3. A
  poll with **more than ten** options (the `Poll` type itself allows up to twelve) is refused with
  `SendResult(ok=False, error="poll_unsupported")` and **no** HTTP call — never truncated, which
  would silently drop a choice from the ballot. `WhatsAppCloudChannel` and `WebChannel` still
  refuse a poll outright, unchanged. No question or option text reaches any log line, and no new
  `event=` is emitted; a failed `sendPoll` is named by class and status with the token masked, like
  any other Telegram send.

## 0.1.14 — 2026-11-18

### Added
- **The gateway now READS a WhatsApp poll vote.** A new inbound `MessageKind.POLL_VOTE` and a
  frozen `PollVote(poll_message_id, poll_id="", selected=None, retracted=False)` carry who voted
  what, on which poll. `InboundMessage.poll_vote` holds it (keyword-only, hidden from `repr` at
  its default, so a message without a vote is byte for byte as before). `EvolutionChannel.parse_inbound`
  gains a `pollUpdateMessage` branch beside the reaction branch: `poll_message_id` is the id of the
  message that CREATED the poll (`pollUpdateMessage.pollCreationMessageKey.id`), and `selected` is
  the chosen option names (`pollUpdateMessage.vote.selectedOptions`) as a tuple when the provider
  delivered a non-empty list of them. An empty `selectedOptions`, a missing `vote`, or no names
  parse to `selected=None` — **UNREAD**, never an abstention: an empty WhatsApp vote is ambiguous
  (a withdrawal or a failed decryption), and counting it as "voted for nothing" would invent a
  result. `poll_id` and `retracted` stay at their defaults on a WhatsApp vote (both are reserved
  for the Telegram `poll_answer`). The group invariants (`participantAlt` resolves the author;
  `fromMe` is dropped) hold as before. No option name reaches a log line, and no new `event=` is
  emitted. `PollVote` is exported from the package.

## 0.1.13 — 2026-11-17

### Added
- **A new outbound `Poll` type, and WhatsApp (`EvolutionChannel`) now SENDS it; the other
  adapters refuse.** `Poll(question, options, multiple=False)` is a frozen dataclass validated at
  construction: the question must be non-empty, there must be 2–12 options, and each option must
  be non-empty and unique ignoring case (the vote comes back BY NAME, so a case-only variation
  would make two votes indistinguishable). Every validation `ValueError` carries a FIXED message
  that NEVER echoes the question or an option. `OutboundMessage.poll` carries it, and `Poll` is
  exported from the package. `EvolutionChannel.send` sends any `text` first, exactly as a plain
  reply does, then `POST /message/sendPoll/{instance}` with
  `{"number", "name": question, "selectableCount": len(options) if multiple else 1, "values":
  options}`; the poll is EXCLUSIVE of the list/buttons bodies. `TelegramChannel`,
  `WhatsAppCloudChannel` and `WebChannel` return `SendResult(ok=False, error="poll_unsupported")`
  and make no HTTP call (the official Cloud API has no poll type; the web widget has no poll
  surface). No question or option text ever reaches a log line.

## 0.1.12 — 2026-11-17

### Added
- **An outbound JPEG or PNG now sends as a VISIBLE IMAGE, not as a document attachment, on all
  three provider adapters.** A new single definition in `cogno_gateway.types` —
  `IMAGE_MIMES = {"image/jpeg", "image/png"}` and `image_mime(mime)` (normalizes case and drops
  MIME parameters, returning `""` for anything else) — decides it. `EvolutionChannel` sends
  `sendMedia` with `mediatype: "image"` and the same four body keys as a document — no `mimetype`
  and no `fileName`, since the server reads the picture's type from the bytes it downloads and a
  file name would make it re-derive the type from the name; `TelegramChannel` calls `sendPhoto`
  (with the caption when present) instead of `sendDocument`; `WhatsAppCloudChannel` sends
  `type: "image"`. Anything else — WebP,
  PDF, or no MIME at all — still goes as a document, byte-for-byte as before. Both names are
  exported from the package.

## 0.1.11 — 2026-11-17

### Added
- **A new `EvolutionChannel.group_info(group_jid)` read — the room's `subject` (its name) beside
  the owner candidates and members, from the SAME `findGroupInfos` call (ZERO extra network
  calls).** It returns `(owner_jids, members, subject)`: `subject` is the room's WhatsApp name,
  returned verbatim as a string for the host to VALIDATE before it ever becomes a name. `subject`
  is THIRD-PARTY text — never read for a decision here and NEVER logged (the only log line stays
  the transport-failure warning, which carries the error class alone). Any failure (non-2xx,
  unreadable, timeout) yields `((), (), "")`.

### Changed
- **`EvolutionChannel.group_participants(group_jid)` is now a thin WRAPPER over `group_info` that
  DROPS the `subject`**, returning `(owner_jids, members)` exactly as before — an older host that
  unpacks the 2-tuple is unchanged, while a newer host calls `group_info` and also learns the
  room's name from the same read.

## 0.1.10 — 2026-11-13

### Added
- **The Evolution adapter EXPOSES the LIDs a WhatsApp group message @-mentions, for a host to
  decide the mention itself.** A new reserved, keyword-only `InboundMessage.mentioned_ids`
  (default `()`, additive and hidden from `repr`/the 1:1 digests at its default, exactly like
  `reply_to_message_id`): with `accept_groups=True`, a group message fills it from
  `data.contextInfo.mentionedJid`, verbatim (`<digits>@lid`). The parser stays PURE and never sets
  `mentions_bot` — a WhatsApp mention is by the bot's own LID, which the library does not know — so
  the HOST matches `mentioned_ids` against the room's stored `bot_lid`.
- **A new `EvolutionChannel.group_participants(group_jid)` read** — the two network reads a host
  asks BESIDE a room's registration (never on a turn) to learn the bot's own LID: `GET
  /instance/fetchInstances?instanceName=<instance>` (a LIST of flat items; the `ownerJid` of every
  item whose `name == self.instance`, as a tuple) and `GET /group/findGroupInfos/{instance}?groupJid=
  <group>` (one flat object; the `(id, phoneNumber)` members — its `subject`, the room's third-party
  name, is never read or logged). It returns `(owner_jids, members)` for the host's
  pure matcher, which applies «exactly one, or nothing» (the gateway surfaces the raw candidates so
  the host can tell a 0-match from an ambiguous >1 — never the first of several). Any failure yields
  `((), ())` (the host then stores no `bot_lid` and a mention cannot fire). The item's `token` (a
  secret) and `number` are never read, returned or logged; the one log line
  (`event=group_participants_failed`) carries only the exception class.

## 0.1.9 — 2026-11-12

### Added
- **The Evolution adapter parses a WhatsApp GROUP message when you opt in (`accept_groups=True`),
  off by default (byte for byte the old drop of every `@g.us`).** With it on, a group `message`
  fills the group fields of `InboundMessage`: `conversation_id` and `sender` are the room
  (`key.remoteJid`, always equal, so a host can never read a group as a 1:1), and `author` is the
  member's PHONE JID taken from `key.participantAlt` (`<phone>@s.whatsapp.net`). The author comes
  ONLY from a phone JID — `key.participant` is always the member's `<lid>@lid`, which does not
  route and is never promoted, so a group message with **no `participantAlt`, an `@lid`, or any
  other host is dropped** (there is no `@lid`→phone bridge to route it). `key.fromMe` still drops
  the bot's own echo. `author_is_bot` is always `False` (WhatsApp has no `is_bot`).
- **A new reserved, keyword-only `InboundMessage.reply_to_message_id`** (default `""`, additive and
  hidden from `repr` at its default, so a 1:1 message is byte for byte as before). The Evolution
  adapter fills it in a group with `data.contextInfo.stanzaId` — the id of the message this one
  QUOTES (a top-level sibling of `message`, null on a plain message, read independently of
  `messageType`). It is exposed so a host can decide `reply_to_bot` itself, against its own record
  of the ids it sent to the room; the parser stays pure and never decides it. `mentions_bot` is
  deliberately NOT set by the Evolution group parser: a WhatsApp @mention names the bot by its own
  `@lid`, which this library does not yet carry.

## 0.1.8 — 2026-11-11

### Changed

- **BREAKING (default): provider webhooks now require a secret by default.**
  `ChannelConfig.require_secret` now defaults to **`None` (unset)**, which means *the kind's
  secure default*: a Telegram / Evolution / WhatsApp Cloud webhook **fails closed** (rejects an
  inbound delivery when no webhook secret is configured — anyone who learns the URL could
  otherwise forge one), while the **web widget stays open** (it is the host's own
  auth/CORS-guarded chat route, with no third party to share a secret with, so failing it closed
  would break the web chat for no gain). An **explicit `True`/`False` is honoured by every kind**:
  a deployment that genuinely has no secret opts out with `require_secret=False`, and a host that
  wants the web widget verified sets `require_secret=True` on it. Read the posture through
  `ChannelConfig.secret_required(default=...)`, never by truthiness. This first shipped
  open-by-default in 0.x; provider webhooks are now secure by default. The refusal log line says
  how to opt out and never logs the secret.

### Added
- **Write-safe send retries for the Evolution and WhatsApp Cloud channels.** A send is now
  retried on a failure where nothing provably reached the provider — a connection failure, a
  `429` (honouring a short `Retry-After`; a value over 5 s is returned as a failure rather than
  waited out, since the send runs inside a turn), or a `502`/`503`/`504` — with a growing
  backoff (0.5 s → 1 s → 2 s, 3 attempts total). A **read timeout is never retried**: it could
  duplicate a message the provider already accepted, which on a per-message/template channel is
  the costly harm. Telegram's existing, deliberate read-timeout retry is unchanged (on a chat
  channel a duplicate beats a silently lost reply). Each retry logs the channel, the error class
  and the attempt number — never the message text or the recipient.

## 0.1.7 — 2026-11-04

### Fixed
- **A markdown table sent to WhatsApp, Telegram or the web widget showed as raw pipes.** None of
  them renders a table (the web widget has no markdown renderer, the same reason its bold cell
  strips), and an instruction to the model not to write one is not a guarantee, so the conversion
  is here, beside the bold dialect, where the channel is known. On those three channels
  `to_channel_markup` now turns every table into a list (`tables_to_lists`, exported): the
  header's cells joined by « — » on the first line, then one `• a — b — c` line per row; the
  `|---|` delimiter row and empty cells are dropped, and a `**bold**` cell is still converted.
  - A table is GFM's: a header row with a pipe, the delimiter row right under it with as many
    cells (`---`, `:--:`, `--:`), then the piped rows. NOT a table, and left byte for byte: a
    line with a pipe in a sentence, piped lines with no delimiter row (dashes in a cell are not
    one), a delimiter of another width, and anything inside a fenced code block.
  - Text with no table is the same string; converting twice equals converting once.
  - `markdown`, `plain` and an unknown channel keep the table. The day the web widget renders
    markdown, `web` leaves the set together with its bold cell.
  - `tests/unit/test_markup_tables.py`, through the three WhatsApp/Telegram adapters to the wire
    and through web's `serialize`.

## 0.1.6 — 2026-11-03

### Added
- **THIS bot joined or left a Telegram group, as one event** (`MessageKind.MEMBERSHIP`, with the
  same `ChannelConfig.accept_groups` switch on). A host that wants to register a room when the bot
  is put in it had nothing to read: `my_chat_member` was not subscribed, and the service message
  that announces the bot arrived as a group message of kind `UNKNOWN`. Measured on `df5b9a0`: a
  `my_chat_member` naming the bot parsed to `None`, and a `new_chat_members` or a
  `left_chat_member` naming it to kind `unknown`.
  - `InboundMessage.membership` (keyword-only, default `None`, out of `repr` at its default like
    the five group fields before it) holds a `Membership(status, title)`. `status` is
    `MEMBERSHIP_JOINED` or `MEMBERSHIP_LEFT`, the provider's vocabulary folded at parse; `title`
    is the room's name. `sender` and `conversation_id` are the room; `author` is empty, because
    who added the bot is not the host's to keep.
  - From `my_chat_member`: `member`, `administrator`, `restricted` with `is_member` → joined;
    `left`, `kicked`, `restricted` without it → left. It is the only shape that reports a removal.
  - From the service messages: `new_chat_members` naming the bot, `group_chat_created` and
    `migrate_from_chat_id` (the new room of a group upgraded to a supergroup) → joined;
    `left_chat_member` naming the bot and `migrate_to_chat_id` (the old room) → left.
  - Dropped: the switch off, a private chat or a channel, a forum, a member that is not this bot
    (by id, or by handle on a user marked `is_bot`). A service message about somebody else parses
    as before.
- **Does the bot read every group message? (BotFather's privacy mode.)**
  `TelegramWebhookRegistrar.reads_all_group_messages(token=…)` and
  `TelegramChannel.reads_all_group_messages()` read `getMe`'s `can_read_all_group_messages`:
  `False` = privacy mode ON, `True` = off, `None` = UNKNOWN (no token, a failed call, the field
  absent or not a JSON boolean) — never a guess. `NullTelegramRegistrar` answers `None`. With
  privacy ON, Telegram delivers to a bot in a group only the commands addressed to it, the replies
  to its messages and the service messages: an @mention alone never arrives, so a host serving
  mentions needs to say so. One parser, `telegram_provisioning.reads_all_of`. The channel's read is
  one `GET`, no retry, a 3 s timeout; a failure logs the class only.
- **`_ALLOWED_UPDATES` gains `my_chat_member`.** A bot registered before 0.1.6 keeps its old
  subscription until `TelegramWebhookRegistrar.register` runs again; until then it still sees a
  join (the service message) and not a removal.

### Unchanged
- The 1:1 parse of every adapter: the corpus digests of `tests/unit/test_inbound_group_fields.py`
  hold. Its `asdict` pin lists the new reserved key at its default, and the Cloud controls compare
  every other key byte for byte.
- No new log line.

### Tests
- `tests/unit/test_telegram_membership.py`: each shape both ways, the controls (another member, a
  person named like the bot, a service message about somebody else), the drops, and the switch.
  10 mutations, each killed. `tests/unit/test_telegram_provisioning.py`: the privacy read, both
  answers, five kinds of unknown, no call without a token, the null. `tests/integration`: the
  registrar subscribes and the update parses; the channel's privacy read over real httpx.

## 0.1.5 — 2026-11-02

### Added
- **`probe(account)` on `EvolutionWhatsAppProvisioner`, `InMemoryWhatsAppProvisioner` and the
  `WhatsAppProvisioner` Protocol: the status, READ-ONLY.** `status()` heals a stale return address
  with `POST /webhook/set/{instance}`, a write on the provider, so a caller answering an HTTP `GET`
  (a dashboard polls one) had no way to ask without writing. `probe()` makes the same two reads
  (`connectionState`, `webhook/find`) and the same comparison (URL, and `headers.apikey` when a
  secret is set), logs `event=webhook_stale` the same way, and stops there: it does not ask
  whether the public URL is alive, because that question only gates a write. The stub has nothing
  to heal, so its `probe()` is its `status()`.

### Unchanged
- `status()` answers exactly as in 0.1.4. The two share one private reading (`_inspect`), so they
  cannot disagree about what counts as stale: wherever `status()` does not write (the address is
  right, there is no `webhook_base`, the probe failed, the public URL is dead) the two return
  equal values, pinned in `tests/unit/test_provisioning.py`.

## 0.1.4 — 2026-11-02

### Added
- **Telegram group chats, opt-in: `ChannelConfig.accept_groups` (default `False`) and
  `ChannelConfig.bot_username`.** With the switch off, every group shape drops at parse exactly as
  in 0.1.3, unconditionally. On, a `group`/`supergroup` `message` parses with the five group fields
  of `InboundMessage` filled:
  - `sender` and `conversation_id` are the ROOM's `chat.id`, and `author` is the member's
    `from.id`. `sender` stays the room on purpose: Telegram numbers messages PER CHAT, so a host
    that deduplicates on `(sender, message_id)` would otherwise drop the same member's message 57
    in a second room as a duplicate of the first. It also keeps a reply sent to `sender` in the room;
  - `author_is_bot` is `from.is_bot`. Telegram can deliver another bot's messages to a bot whose
    privacy mode is off or that is an admin ("Bot-to-Bot Communication",
    https://core.telegram.org/bots/features, read 2026-11-02);
  - `mentions_bot` is read from `entities` (or `caption_entities` on media). A `mention` counts
    when its text is `@<bot_username>` (any case, with or without the configured `@`), a
    `text_mention` when its user is this bot, and a `bot_command` when it is addressed
    `/<cmd>@<bot_username>`. **Offsets and lengths are UTF-16 code units**, the Bot API's unit, so a
    mention after an emoji outside the BMP is found where a code-point slice would miss it. The text
    alone is never read: the handle inside a URL carries no entity and is no mention. A malformed
    entity is skipped, never raised, and a `bool` is not an offset. No `bot_username` → never a mention;
  - `reply_to_bot` is true when `reply_to_message.from` is this bot: by the id in the token's
    prefix (`<bot id>:<secret>`), or, for a token without one, by the handle on a user Telegram
    marks `is_bot`, so a person whose username equals the handle is not the bot.
- **Still dropped with the switch on:**
  - a group button tap or reaction (Phase 1 sends no buttons to a room);
  - a message posted on behalf of a chat (`sender_chat`: an anonymous admin, a linked channel's post);
  - a message with no `from`;
  - a forum supergroup (`is_forum`), whose topics a reply would have to address.
- **`OutboundMessage.reply_to_message_id`** (default `""`). Telegram threads the FIRST text chunk
  to it (`reply_parameters`, with `allow_sending_without_reply`), so a room sees whom the bot
  answers. A value that is not a positive integer sends exactly as before, and the other adapters
  ignore the field.

### Unchanged
- Evolution (`@g.us`) and WhatsApp Cloud (`group_id`) still drop every group message. The 1:1
  parse of every adapter is the same with the switch on or off: same `repr` (the twins in
  `tests/unit/test_telegram_group_parse.py`, beside the 1:1 corpus digests of
  `tests/unit/test_inbound_group_fields.py`, taken on `3ff003b`, which still hold).
- No new log line.

### Not in this release
- Which rooms may reach a turn, which trigger counts and who may speak are the HOST's decisions;
  this library only parses. A host moves its pin to read the fields.
- `my_chat_member`, which would let a host discover the rooms the bot is put in, is not added to
  `_ALLOWED_UPDATES`, so no bot has to re-register its webhook.

## 0.1.3 — 2026-10-23

### Fixed
- **A failed Telegram send no longer reports the bot token, in the log or in `SendResult.error`.**
  The token is in the path of every Bot API URL (`/bot<TOKEN>/sendMessage`), and httpx writes the
  request URL into the text of the `HTTPStatusError` that `raise_for_status` raises. For an answer
  with no body (a redirect, a proxy's 5xx) `_error_detail` fell back to that text, and the
  `event=send_failed` WARNING line logged it. Measured on 0.1.2 with a planted token over real
  httpx (`MockTransport`): a 502 and a 302 with no body, and a 500 whose HTML echoed the URL, each
  put the token into `SendResult.error` and into the log; Telegram's JSON description did not.
  - `event=send_failed` now reads `sent=<n> error=<ExceptionClass> status=<code|none>` and carries
    nothing the exception or the provider wrote. `event=send_retry` reads `after=<ExceptionClass>`.
  - `SendResult.error` for an answer with no body is `<status> <ExceptionClass>`
    (`502 HTTPStatusError`), never the exception's text.
  - Every text that does reach `SendResult.error` (Telegram's description, a non-JSON body, a
    transport error's message) has the token masked as `[token]`, as written and percent-encoded
    in either case, so `/bot<TOKEN>/` reads `/bot[token]/`. An error text with no token in it is
    kept byte for byte, including a description that says "bot".
  - `tests/unit/test_telegram_send_error_carries_no_token.py` is the sentinel: a planted token over
    real httpx, and no 6-character window of it in any record the package logs or in
    `SendResult.error`, across seven failing shapes and all four Bot API calls a send makes, each
    proving first that the token was in the failing request's URL. Its controls keep a description,
    a description naming the bot, a plain-text body and a read timeout whole.

### Not in this release
- `fetch_media` still lets the `HTTPStatusError` of `getFile` or of the download propagate, and its
  text carries the URL with the token. Changing what it raises changes what a host catches, so it
  is left to its own change; a host that logs that exception's text logs the token.
- httpx's own `httpx` logger writes every request URL, token included, at INFO. That logger is the
  host's to configure (`LOGGING.md`).

## 0.1.2 — 2026-10-21

### Fixed
- **A WhatsApp Cloud reply in a group is dropped at parse, like every other adapter's group
  traffic.** Meta delivers a reply in a group the business created through its Groups API under
  the same `messages` webhook field as a 1:1 message, and marks it only by a `group_id` inside the
  message object, with `from` set to the participant ("The `message` object includes a `group_id`
  field to indicate this is a group message",
  https://developers.facebook.com/documentation/business-messaging/whatsapp/groups/groups-messaging/,
  read 2026-10-21). `WhatsAppCloudChannel` did not read it, so the reply ran a turn as the
  participant and the answer went to them in private. `WhatsAppCloudChannel._is_group` now drops
  it in `parse_batch` (and so in `parse_inbound`), for every message kind, without dropping the
  1:1 messages delivered beside it and without logging it as a parse failure. The drop is still
  unconditional: no group field is filled and nothing of a group reaches a host.
- **A `group_id` that names no group stays a 1:1 message** — absent, JSON `null`, empty or blank.
  Meta's page says nothing of an empty one; an empty value is no group a reply could be addressed
  to, the adapter already reads a present-but-null field as absent, and dropping a real 1:1
  message on a blank key would lose it with nobody told. Those four shapes parse byte for byte as
  on `6e7dc71` (`repr` and `asdict` digests taken there), and the 26-message 1:1 corpus is
  unchanged. The strict `xfail` `test_a_cloud_group_reply_is_not_dropped_yet` is gone: the Cloud
  shapes (text, interactive, template button, reaction, location, image, unknown) joined the drop
  table of `tests/unit/test_inbound_group_fields.py`, each beside its twin without the `group_id`.

## 0.1.1 — 2026-10-21

### Added
- **`InboundMessage` reserves the fields a group chat needs — and nothing reads or fills them
  yet.** A group separates WHERE a reply goes from WHO spoke; the model had only `sender` for
  both. Five keyword-only fields, each at the value that IS the 1:1 case: `conversation_id`
  (`""` = reply to `sender`), `author` (`""` = the sender wrote it), `mentions_bot`,
  `reply_to_bot`, `author_is_bot` (`False`). **Group traffic is still dropped at parse,
  unconditionally** — Telegram `group`/`supergroup` (message, button tap, reaction) and Evolution
  `@g.us` (message, presence) — so a host still only receives 1:1 messages, and for those the
  change is invisible: `tests/unit/test_inbound_group_fields.py` parses a fixed 1:1 corpus
  through all four adapters (26 messages) and pins `repr` byte for byte against digests taken on
  `3ff003b`; `__match_args__`, positional construction and the order of the old fields are the
  old ones. The fields stay out of `repr` while at their default (`InboundMessage.__repr__`).
  `dataclasses.asdict` is the one place they appear, and it is pinned exactly: the five keys at
  their default, every other key byte for byte the old one. `dataclasses.replace` carries them
  through (a host normalises the WhatsApp `sender` that way).
- **Known gap, written down instead of pinned as correct:** WhatsApp Cloud delivers a reply in a
  group the business created through Meta's Groups API under the same `messages` webhook field,
  with a `group_id` inside the message object (Meta's Groups API docs, read 2026-10-21), and
  `WhatsAppCloudChannel` does not read it — such a reply is parsed as a 1:1 message of the
  participant. `test_a_cloud_group_reply_is_not_dropped_yet` is a strict `xfail` describing the
  drop; it turns into a failure the day the parser is fixed, so the fix has to flip it.

- **The Telegram twin of the WhatsApp provisioner** — `cogno_gateway.telegram_provisioning`
  (`TelegramWebhookRegistrar`, `NullTelegramRegistrar`, `build_telegram_registrar`), exported at
  the package root. The library declared this hole by omission: `TelegramChannel` **verifies**
  `X-Telegram-Bot-Api-Secret-Token` on every delivery, fail-closed in production, and nothing
  here ever told Telegram to **send** one. Verification without registration is half a lifecycle
  — an application pairing a bot from its own admin surface got a channel born with no webhook
  and no secret, the only writer in existence was an operator shell script, and "which features
  work" therefore depended on which writer ran last. `register` (`setWebhook`), `unregister`
  (`deleteWebhook`, with the 24-hour backlog as an explicit `drop_pending` choice rather than a
  default nobody sees), and `bot_username` (`getMe`, best-effort: a label must never fail an
  activation that worked). Errors come back as `(False, description)` in Telegram's own wording.
  Moved in from an application that had written it alone; a webhook REGISTRAR belongs beside the
  channel that VERIFIES what the registration causes to be sent, and the `allowed_updates` list
  is now one definition instead of two that drift.

- **The markup conversion now leaves a record** — `channel=… event=outbound_markup
  chars_in=… chars_out=…`, at INFO, from every adapter that sends. It exists because the
  question "does the `**` still reach the contact?" had no column anywhere that could answer
  it: the host persists the reply before the adapter sees it, its own `outbound_attempted
  chars=` is measured on the line above `channel.send(...)`, and the conversion happens inside
  `send`. **Lengths only, never the text** — the outbound reply is the contact's own data, and
  a log that carried it would open a store of personal data to close a hole in observability.
  One line per outbound message, not per chunk.

### Fixed
- **The outbound connection falls back across address families, on BOTH halves of the bind.**
  A reply did not leave the box because the connection bound to an IPv6 address that completed
  the TCP handshake and then never completed the TLS one; it was contained by hand with a line in
  `/etc/hosts`, which is not code. The stack below does less than it looks like: anyio races the
  TCP connect across families (RFC 6555), but `httpcore` runs `start_tls` on the single stream
  that won that race, with no address left to go back for — and the address that answers TCP
  instantly is the one that wins. `cogno_gateway.net` now walks the families itself (one address
  per family, IPv6 then IPv4, `COGNO_HTTP_IP_FAMILY=auto|ipv4|ipv6`), falling through on a dead
  connect *or* a dead handshake. SNI and certificate verification still name the provider — the
  address is chosen below the origin, never by rewriting the URL. When nothing connects, the
  error names the families: `ip_family_exhausted (ipv6: ConnectTimeout; ipv4: ConnectError)`.
- **Connect and read are separate timeouts.** `ChannelConfig.timeout` was handed to httpx as one
  number covering connect, read, write and pool alike, so an address that never answers could
  spend the budget meant for a provider taking its time. Connect is now short (5 s,
  `COGNO_HTTP_CONNECT_TIMEOUT`, never longer than the read budget); `ChannelConfig.timeout` is
  the read budget it always described. Every adapter builds its client through the one
  constructor `build_async_client`, pinned by a guard derived from the package.

### Changed
- **The version is now `0.1.1`** (`pyproject.toml`). This heading was `Unreleased`; every entry
  under it — the ones above and below, unreleased since `0.1.0` — ships with this number.
- `httpx>=0.27` and an explicit `httpcore>=1.0`: the family fallback is installed as an
  `httpcore` network backend, and 0.27 is the first httpx line with the 1.x pool shape it needs.

- **Outbound markup is converted per channel.** WhatsApp bold is a SINGLE asterisk; the
  markdown a voicer writes is a double one, and nothing converted between them, so replies
  reached the contact reading `**Setembro de 2026**`. Every adapter now converts on the way
  into the provider payload (`to_channel_markup`, exported): `*bold*` on WhatsApp, stripped on
  Telegram (this gateway sets no `parse_mode`) and on web (the widget renders
  `whitespace-pre-wrap` with no markdown renderer). A delimiter swap by
  CommonMark's flanking rule, not a markdown renderer — `2 * 3 * 4`, globs and unpaired `**`
  are left exactly as written — applied before chunking and idempotent.

## 0.1.0 — 2026-07-25

First public release on PyPI.

Messaging transport edge for the Cogno cognitive pipeline — Telegram / WhatsApp (Evolution) / Web channel adapters behind a normalized, content-typed message model
