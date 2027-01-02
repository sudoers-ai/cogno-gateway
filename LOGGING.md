# Logging — convenção desta lib

Esta biblioteca **emite** logs; o **host configura** (handlers, formato, nível,
contexto de tenant). Regras:

1. Use `logging.getLogger(__name__)` no topo do módulo. Nada de handlers,
   formatters, `basicConfig` ou um `get_logger` próprio.
2. Mensagem = só o fato de domínio, em `key=value`, sempre lazy:
   `logger.warning("channel=%s event=verify_failed reason=%s", ch, reason)`.
   NÃO coloque tenant_id / timestamp / channel na mensagem — o host injeta
   via contextvars + Filter no root logger (carimbado em todo LogRecord).
3. Níveis:
   - **ERROR**  → nunca aqui; erro fatal vira exceção e propaga (host loga ERROR).
   - **WARNING**→ condição recuperada/tratada (fallback, parse coercion, verify falho).
   - **INFO**   → marco caro e raro; NÃO happy-path por request — com **uma
                  excepção declarada**, o `outbound_markup` da nota abaixo.
   - **DEBUG**  → trace de fidelidade total (payloads). DEV-ONLY, jamais ligado
                  em produção multi-tenant. Redija secrets (apikey).
4. Controle de nível é por pacote: `logging.getLogger("cogno_gateway").setLevel(...)`.

O host anexa o handler (TenantFilter + JsonFormatter) ao root logger real;
veja `cogno/core/logging.py` no host como referência.

## Nota específica do cogno-gateway

- **WARNING** em `verify()` falho (assinatura/secret/apikey inválida) e num send que
  falhou (`SendResult.ok=False`).
- **WARNING também num send que RECUPEROU**, e é a excepção à linha acima: o
  `event=send_retry attempt=2` do Telegram dispara quando a 1.ª chamada HTTP falhou
  por transporte, e a chamada seguinte pode ter sucesso — `SendResult.ok=True`. Não é
  um caminho feliz a gritar: é o único registo de que aquela resposta pode agora
  existir **duas vezes** no telemóvel do contacto, e sem esta linha não há como
  contá-lo depois. O `after=` traz SÓ a CLASSE da excepção, nunca o `str(exc)`: num
  `ReadTimeout` ele é vazio e faria a linha dizer `error=`, indistinguível de «não
  houve erro», e nenhum texto escrito pela excepção entra numa linha de log.
- **`event=send_failed` carries `sent=<n> error=<class> status=<code|none>` and nothing else, on the three
  adapters that call a provider** (Telegram, Evolution, WhatsApp Cloud). An exception of the HTTP client may
  quote the request it is about, and the request carries the channel's credential, so its text is never in
  a line of this package: `cogno_gateway.failure` is the one definition of what a failure says.
  `SendResult.error` follows it: `<status> <class>` or the class alone, and the address families tried when
  none connected. Telegram's own wording ("chat not found") goes to the host there too, with the bot token
  masked as `[token]`, by its value and by its place in the address.
- **`error=CredentialError` is a credential no request can carry**, refused before there is a request
  (`cogno_gateway.credential`): `SendResult.error` is `credential_invalid`, and nothing was sent. It is
  never the client that finds out, so the client's own loggers have no failed request to describe.
- **O `event=group_participants_failed` do Evolution traz SÓ `error=<classe>`.** É a única
  linha de `EvolutionChannel.group_participants` (a leitura que um host faz ao lado do registo
  de uma sala para aprender o LID próprio do bot, nunca num turno). Dispara em qualquer falha das
  duas leituras (`fetchInstances` / `group/participants`) e leva apenas a CLASSE da excepção —
  nunca o `str(exc)`, nunca o `apikey` do header, e **nunca o `token`/`number` do item de
  `fetchInstances`** (desse item só se lêem `name` e `ownerJid`; o segredo e o número nem são
  lidos). Não há linha de caminho feliz: o sucesso devolve `(ownerJid, membros)` sem registar nada.
- **O logger `httpx` é do host, e escreve o URL com o token.** O httpx regista cada
  pedido em INFO (`HTTP Request: POST https://api.telegram.org/bot<TOKEN>/…`), também os
  que correm bem. Esta lib não mexe no nível de um logger alheio (regra 1); um host que
  põe a raiz em INFO mantém `logging.getLogger("httpx")` em WARNING. É um requisito do
  host, e o host de referência já o cumpre: a sua configuração de logging de produção
  fixa o `httpx` em WARNING entre os tectos por pacote.
- **The same holds for the `httpcore` loggers, at DEBUG.** They trace each step of a request, the failed
  ones with the text of their own exception, and those lines are not this package's. A host that turns the
  root to DEBUG keeps `logging.getLogger("httpcore")` above it.
- **`event=mentions_unsupported` and `event=mention_token_absent` carry NO id** — a mention's
  `user_id` and `label` are the member's own data, so neither ever reaches a log line (the same rule
  as `outbound_markup` below). `mentions_unsupported` is a WARNING on a send that was given
  `OutboundMessage.mentions` on a channel that cannot @-notify (the WhatsApp Cloud API, which has no
  groups, and the web widget): the text goes out as-is, so the line is the only record that a
  requested notification did not happen. `mention_token_absent` is a WARNING on `EvolutionChannel` and
  `TelegramChannel` when a mention's token is not in the text: on Evolution that id is dropped from the
  `sendText` `mentioned` array and on Telegram no `text_mention` entity is placed (either would notify
  nobody), and the line names neither the id nor the text.
- **INFO em `event=outbound_markup`, e é a segunda excepção declarada** — esta à
  regra «INFO não é happy-path por request». A linha dispara em **todos** os
  envios e mesmo assim tem de ser INFO: a conversão de negrito por canal acontece
  **dentro** do `send`, e **nada persiste o payload já convertido**. O host grava
  a resposta ANTES do adaptador e mede o seu `event=outbound_attempted chars=` na
  linha acima do `channel.send(...)`, portanto a pergunta «o `**` ainda chega ao
  contacto?» não tinha coluna nenhuma que a respondesse — em nenhum sentido. Em
  DEBUG ficaria atrás de um interruptor que em produção está desligado, que é o
  mesmo que não existir. O custo está medido e é limitado: **uma linha por
  mensagem enviada, não por chunk** (a conversão corre antes do chunker).
- **O `outbound_markup` nunca leva o texto** — e isso é a decisão, não uma
  omissão. A resposta de saída é o dado do contacto: nome, número, os valores que
  uma ferramenta leu. Um log que o incluísse abriria um depósito novo de dados
  pessoais para fechar um buraco de observabilidade, que é a troca que o allowlist
  de PII de saída já recusa uma camada acima (guarda digests, nunca valores).
  `chars_in`/`chars_out` respondem ao que foi perguntado — correu, e mudou alguma
  coisa? — sem um byte da mensagem.
- O `chars_in` deve bater com o `chars=` do `outbound_attempted` do host **no
  mesmo turno**: é a junção que fecha o par pré-adaptador/pós-adaptador, e uma
  divergência diz que alguma coisa mexeu no texto entre as duas.
- O `channel=` desta linha é o rótulo do próprio módulo, como em todas as outras:
  `whatsapp` (Evolution) e `whatsapp_cloud` (Cloud API) partilham a célula
  `whatsapp` da tabela de markup, e o rótulo é o que os distingue. Qual dialecto
  correu lê-se melhor no par de números do que na tabela: a troca perde um
  carácter por delimitador, a remoção perde dois.
- **WARNING em `event=typing_failed`, com `error=<classe>` (falha de transporte) OU `status=<código>`
  (resposta 4xx/5xx).** É a única linha de `send_typing` (o indicador "a escrever…", o irmão de saída
  do `parse_presence` de entrada): dispara em `TelegramChannel` (`sendChatAction`) e em
  `EvolutionChannel` (`/chat/sendPresence`) em dois casos — quando a única chamada HTTP ao provedor
  falha por transporte (leva `error=<classe>`), e quando o provedor responde `>= 400` (leva
  `status=<código>`, um inteiro). É uma condição RECUPERADA por construção — o indicador é efémero e
  best-effort, nunca levanta para o turno que corre por trás dele, e devolve `False` em vez de falhar;
  o keepalive do host chama-o outra vez daí a segundos. O `status=` existe porque uma resposta 4xx/5xx
  era antes INVISÍVEL (devolvia `False` sem registar nada) e o keepalive parava em silêncio. Leva
  apenas a CLASSE da excepção ou o CÓDIGO inteiro, nunca o `str(exc)` (um URL da Bot API leva o token),
  nunca o corpo da resposta, e nunca o `number`/`chat_id` do destinatário. Não há linha de caminho
  feliz: o sucesso devolve `True` sem registar nada, e um canal sem superfície de "a escrever" (Web,
  WhatsApp Cloud) devolve `False` sem chamada e sem log.
- **WARNING em `event=ip_family_fallback`** — mesma excepção que o `send_retry`: é uma condição
  RECUPERADA. A mensagem saiu, e esta é a única linha que diz que uma família de endereços teve
  de ser abandonada para que saísse. O `phase=` distingue as duas metades da ligação (`tcp` = o
  endereço não atende; `tls` = atende e o handshake nunca fecha) porque só a segunda é a que a
  pilha por baixo não resolve sozinha. O bind normal é **DEBUG** (`event=ip_family_bound`).
- **Nem o host nem o endereço aparecem nestas linhas.** O `base_url` de uma Evolution é a
  instância do próprio inquilino, e um IP resolvido não acrescenta nada que a família já não
  diga. O mesmo vale para a mensagem de `ip_family_exhausted`, que é devolvida em
  `SendResult.error` e portanto vai parar ao log do host.
- **WARNING em `event=ip_family_invalid` / `event=connect_timeout_invalid`**, uma vez por
  processo e não por mensagem: a configuração é lida à entrada de cada envio, e um valor mal
  escrito escreveria uma linha por mensagem — a forma que transforma um log em ruído e um log
  ruidoso num log ignorado.
- **WARNING em `event=ip_family_unavailable`** — o httpx deixou de expor o sítio onde a queda de
  família se instala. O envio continua a funcionar (sem a queda); a linha existe porque uma
  protecção que desaparece em silêncio é pior do que não a ter.
- **WARNING on `event=answer_not_read`, with `reason=`, `status=` and `bytes=` only.** A server answered and the
  answer was not read to its end (`AnswerReadError`), so the call failed although the request went out. `reason=` is
  `bytes` (it passed `MAX_ANSWER_BYTES`, as it came or as it opened), `seconds` (it went on past
  `MAX_ANSWER_SECONDS`), `encoding` (a coding that is not opened here, or a gzip that is not one) or `cut` (the
  connection was lost after it began; never for a `GET`). `bytes=` is how many had come. Nothing of the answer, the
  address or the request goes in. After a send it says that the message may have arrived; for a media file, `bytes`
  says that the file is heavier than this host takes.
- **WARNING on `event=public_url_unreachable`, with `url=` and `error=<class>`.** One failed probe of the
  deployment's OWN advertised address (`probe_url`): a fact, not yet an outage, so whoever raises the
  alarm counts how many failed in a row. The address is the operator's and is what providers were told,
  like the `base=` of `webhook_base_unreachable`; the exception goes by its class only. An address that
  answers with an error status is reported by the return value and logs nothing.
- **`event=telegram_webhook_heal` and `event=telegram_webhook_sweep_swept` are the periodic pass of
  `telegram_webhook_sweep`, and carry no token.** The first is one line per bot that was not already
  right: `outcome=healed|skipped` is INFO, `outcome=unauthorized|failed` WARNING with `status=`,
  `step=read|register` and `error=<class>`; `outcome=public_url_down channels=<n>` is one WARNING for the
  whole pass, which touched nothing. The second is one INFO at the end of a pass (`source=`, `healed=`):
  a milestone every few minutes, not per request. This runs outside any request, so the host's tenant
  context is not there: `tenant_sha=` is the digest the host's `fingerprint` makes, or `-`, and never the
  id. The Bot API URL, the text of an exception and Telegram's own description never go in these two. A
  registration Telegram refuses leaves the registrar's own WARNING as well, `telegram_setwebhook_failed`. The
  pass asks for nobody, so the reason is in no line: to read it, register that channel by hand.
- **The registrar's lines name the webhook key by its digest, `key_sha=`, and an answer by its `status=`.** Neither
  the key nor the description is in any of them: `telegram_setwebhook_failed` (`key_sha=`, `status=`),
  `telegram_setwebhook_error` (`key_sha=`, `error=<class>`), `telegram_deletewebhook_failed` (`status=`) and
  `telegram_deletewebhook_error` (`error=<class>`). `key_sha=` is the first 12 hexadecimal digits of the key's
  SHA-256 (`cogno_gateway.failure.key_sha`): a host that gives that function as its `digest` reads the same value in
  every line about one key. The description goes to the caller, with the bot token masked.
- **WARNING on `event=webhook_stale`, with `instance=`, `reason=url|auth_header`, `actual_sha=` and `expected_sha=`.**
  Evolution delivers an instance's messages somewhere else, or without the secret. The two are digests of the address
  it holds (`-` for none) and of the one it should hold, which has the webhook key in it. One `actual_sha=` that comes
  back on every pass is another writer putting its own address there.
- **WARNING on `event=outbound_address_refused`, with `surface=` and `reason=` only.** A destination
  somebody typed was not public. `surface=` is the door (`channel_use`, `channel_media`, or the name a host
  gives its own), `reason=` is `internal`, `unresolved` or `invalid`. `internal` is also what a check that
  could not be made says: many of them at once, for addresses that were fine, is an `own_urls` reader that
  raises or answers something that is no address. The address, the host name and what
  it resolved to never go in: the first two are the customer's, and the third is a map of the network. A
  host that names the tenant some other way passes its own `on_refused` and this line is not written.
- **`cogno_gateway.ingress` logs twelve events, and no line of it carries a webhook key, a secret, an address or
  a person's id in clear.** A tenant is `tenant_sha=` and a conversation `session_sha=`: the digest the host's
  `digest` makes, or `-`. `error=` is an exception's class. `provider=` and `family=` are one plain word, or
  `-` for a stored value that is not one.
  - **INFO on `event=inbound_accepted`, one per message: like `outbound_markup`, a declared exception to rule
    3.** Written before the 202 with `channel=`, `sender_sha=`, `message_id=` and `batched=`: a delivery whose
    task dies has no other trace. `message_id=` is `sha:<digest>` of the provider's id, which may have the
    contact's number encoded in it, and which the browser writes on a web widget. A `channel` that is not
    shaped like a name goes the same way.
  - WARNING on `event=inbound_window_slow_close` (`session_sha=`): a message that could not join a window
    stopped waiting for its owner, so the two may be answered out of order. WARNING on
    `event=inbound_window_aborted` (`session_sha=`, `buffered=`): the process stopped with messages waiting;
    the provider was already answered, so that many texts are lost.
  - WARNING on `event=inbound_text_cut` and on `event=turn_text_cut` (`channel=`, `chars=<n>`): one message, or
    what one turn was about to read, was longer than the host's ceiling, and only its beginning is read.
    `chars=` is how long it was, and what it said is on no line.
  - WARNING on `event=webhook_key_claimed_twice` (`key_sha=`, `claims=<n>`, `tenant_sha=<a>,<b>`,
    `error=WebhookKeyCollision`): that many channels hold one webhook key, so it opens for none of them until
    one is left. `key_sha=` is the host's digest of the key. Once per claim after the first.
  - WARNING on `event=channel_provider_ambiguous` (`tenant_sha=`, `family=`, `candidates=<n>`): two live
    channels of one family, and one had to be chosen.
  - WARNING, one per row while channels are built: `event=channel_secret_missing` (built, and it rejects every
    delivery until it has one), `event=group_bot_handle_missing` (a mention never calls the bot),
    `event=channel_build_failed`, `event=channel_unknown_provider` and `event=channel_row_skipped` (that row is
    not live and the others are; `error=WebhookKeyCollision` is a key that another channel claims too).
- **The lines of `cogno_gateway.groups` say what went wrong with a room and never which room.** No room id or
  name, no member's id, phone or label, no LID, no webhook key and no amount goes in any of them; an
  exception goes by its class. A host that needs the room looks it up by its own request context.
  - WARNING with `error=<class>`, each one a step that was given up while the rest went on:
    `event=group_membership_failed` and `event=group_room_register_failed` (the room stays as it was),
    `event=group_member_link_failed` and `event=group_member_create_failed` (one per contact of an import, or
    one for the whole when the directory could not be read), `event=known_room_members_read_failed` (only who
    spoke is known), `event=group_door_store_failed` and `event=group_door_flag_failed` (the door is shut).
  - WARNING on `event=group_budget_unreadable`, with `reason=`: the room is silent because its cap could not
    be compared with its spend. `cap_not_a_number`, `cap_not_positive`, `share_not_a_fraction`, `no_scope`,
    `no_reader`, `spend_not_an_amount`, or `reader_failed` with `error=<class>`. A cap that was simply reached
    logs nothing here: the caller knows it and says so.
  - INFO on `event=group_members_imported`, one per import an operator asked for: `outcome=`, five counts and
    `applied=`. INFO on `event=imported_members_left_out`, with `outcome=` and `count=`: a notice names fewer
    people than the application's list of the room.
- Parse/send de happy-path é **DEBUG** (o host é dono do ciclo de request). Isto inclui o
  `parse_own_message` (a irmã de `parse_inbound` que lê uma mensagem `fromMe` vinda de outro
  aparelho): é um parser puro e **não emite log nenhum**. O `OwnMessage.source` — o palpite do
  provedor sobre o aparelho que enviou, pelo formato do id — existe só para o host registar; a
  lib nunca decide por ele.
- O **payload bruto** do webhook vai em **DEBUG** (dev-only) e a **`apikey` da
  Evolution é redigida mesmo em DEBUG** — secret ≠ conteúdo de usuário; vazar
  credencial em log de dev ainda é inaceitável.

### `cogno_gateway.relay`

What this sub-package sends is not the reply of a turn, so its lines are few and one per message at most.
`tenant_sha=` and `to_sha=` are what the host's `digest` makes of an id, and `-` without one. An exception
goes by its class. A message, a name, an address or a transcript never go in. `reason=` takes a value of a
CLOSED set, written in code: `notifier.REASONS`, or the `reasons` the host builds its `HumanRelay` with, and
`other` for anything else. `provider=` and `channel=` are the names code gives an adapter, written only when
they are one plain lower-case word.
`tests/unit/test_relay_logging.py` compares this list with the code.

- **WARNING `event=notice_not_sent`**, with `state=not_sent|unknown`, `reason=` (a word of
  `notifier.REASONS`) and `error=<class|none>`: a notice that did not go out, or may not have. It is the
  only record of a message nobody is waiting for.
- **INFO `event=notice_sent`**, with `channel=`, `kind=text|media|audio|poll` and `counted=`: the notice
  left, and whether the host counted it.
- **INFO `event=notice_rehearsed`**, with `provider=`, `kind=` and `chars=`: a message of a rehearsal
  company. It was not sent.
- **WARNING `event=notice_hook_failed`**, with `hook=on_sent|on_usage|on_told|keep_note` and
  `error=<class>`: the message left, and something the host does with it did not happen.
- **WARNING `event=preferred_channel_read_failed`**: the directory did not answer, so the message goes to
  the contact it was addressed to. **WARNING `event=preferred_channel_down`**: the preferred channel
  certainly delivered nothing, and the other one is tried.
- **INFO `event=relay_role_refused`**, with `token=` (the role the decision used, from a closed set) and
  `reason=` (one of the host's `reasons`, or `other`): no person was called, because the role is not a contact's.
- **WARNING `event=relay_send_failed`**, with `to=agent|client`, `state=` and `error=`: one message of a
  handoff that did not arrive, or may not have. **WARNING `event=relay_hook_failed`**, with `hook=` and
  `error=`: a reader or a hook of the host failed, and the handoff went on without it.
- **WARNING `event=relay_lines_not_carried`**, with `kept=<n>`, `of=<n>` and `error=<class|none>`: of what a
  contact wrote while waiting, that many lines did not reach the attendant. The channel refused them twice, or
  the conversation ended first. They are among the messages of the store. A conversation that ended before its
  notice was accepted writes no such line, and nobody read anything of it.
- **INFO `event=relay_command_not_carried`** and **`event=relay_repeat_dropped`**: something the attendant
  wrote did not go to the contact, because it is a slip of a command or the message they had just sent.
  **INFO `event=relay_late_refused`**: it was written before they were told whom they are with now, or while
  nobody can say that they were, so it may have been for somebody else.
- **INFO `event=relay_reminder_sent`**, with `state=`: once in the life of a conversation.
- **WARNING `event=ledger_store_failed`**, with `op=` and `error=<class>`: the store of the send ledger did
  not answer, and the caller got the `UNKNOWN` of that call.
  **WARNING `event=ledger_not_recording`**, with `reason=no_store`: an armed company whose ledger has
  nowhere to be written.

## `rooms`

The package logs at two levels: WARNING for a failure it recovered from, INFO for a fact somebody counts.
No line holds a room, a person, a tenant or a piece of text: `error=` is the exception's class, `op=` and
`book=` are closed words. `tests/unit/test_rooms_logging_catalogue.py` compares this table with the code.

| Event | Level | Fields | When |
| --- | --- | --- | --- |
| `group_room_buffer_failed` | WARNING | `op` `error` | the room's buffer did not answer; the turn went on without it |
| `group_room_digest_failed` | WARNING | `error` | the host's detector failed on one line of the room; it adds nothing |
| `group_room_lock_timeout` | INFO | `waited_ms` | a call found its room busy and stayed silent; `none` is «not measured» |
| `group_room_busy_record_failed` | WARNING | `book` `error` | one of the host's two books did not take the busy call |
| `group_offtopic_store_failed` | WARNING | `op` `error` | the off-topic counter or the pause could not be read or written |
| `group_author_muted` | INFO | — | the pause of a member of a room began |
| `private_author_muted` | INFO | — | the pause of a contact in a private chat began |
| `group_history_write_failed` | WARNING | `op` `error` | the long store did not take a line, or a purge of it failed |
| `group_history_read_failed` | WARNING | `op` `error` | the long store could not be read; it is «not known», never zero |
| `group_history_expired` | INFO | `count` | a sweep removed lines past their retention |

## `rooms.live`

A turn nobody asked for says once what became of it, in INFO, and WARNING is a step that failed and ended in
silence. No line holds a room, a person, a tenant or a piece of text: `mode=` is one of `modes.MODES`,
`reason=` one of `turn.REASONS`, `stop=` a word of the host's own `known_stops`, or `other`, or `none`, `op=`
a closed word, and `error=` the name of a class. `tests/unit/test_rooms_live_logging.py` compares this table
with the code.

| Event | Level | Fields | When |
| --- | --- | --- | --- |
| `group_engage_spoke` | INFO | `mode` | the bot spoke without being called |
| `group_engage_silent` | INFO | `reason` `stop` | a line was considered and the bot said nothing; a switch that is off and a message that is not text write no line |
| `group_engage_hushed` | INFO | — | a member asked the bot to stop, and the room is quiet from now on |
| `group_engage_step_failed` | WARNING | `op` `error` | a setting, a reader, the turn or the send of the host raised, or gave what it may not |
| `group_engage_store_failed` | WARNING | `op` `error` | a mark or a count of the room could not be read or written; the brake is on |
