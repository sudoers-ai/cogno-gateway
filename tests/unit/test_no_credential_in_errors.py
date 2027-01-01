"""No failed provider call reports the credential it was made with: not in a log record, whoever writes
it, not in an exception that reaches the caller, not in a returned field.

An HTTP client may quote the request it could not make, in its exception and in its own trace. So the
client here is the real ``httpx.AsyncClient`` over its real transport and connection pool, with only the
network under them replaced by an in-process stream, and the records read are those of EVERY logger with
the root at DEBUG. A test double that raises an error of its own could only show the text its author
thought of.

Every case drives one provider call with a planted credential no request can carry, and looks for the
middle of it on every surface a handler or a caller can print. Controls keep the absence honest: the call
must have been refused, with the code that says so; a good credential over the same rig sends, with the
client's own loggers writing; and the check itself must see a planted value on each surface.
"""

from __future__ import annotations

import html
import json
import logging
import traceback
from types import SimpleNamespace
from urllib.parse import quote

import httpcore
import httpx
import pytest

from cogno_gateway import (
    ChannelConfig,
    EvolutionChannel,
    MediaRef,
    OutboundMessage,
    Poll,
    Reaction,
    TelegramChannel,
    WhatsAppCloudChannel,
)
from cogno_gateway import credential, failure, net
from cogno_gateway.outbound_address import OutboundGuard
from cogno_gateway.provisioning import EvolutionWhatsAppProvisioner
from cogno_gateway.telegram_provisioning import TelegramWebhookRegistrar
from cogno_gateway.telegram_webhook_sweep import http_info_reader

_REAL_ASYNC_CLIENT = httpx.AsyncClient

#: Planted, never a real credential. ``MIDDLE`` is what a leak would show, whatever surrounds it.
MIDDLE = "PLANTEDqZr4w9Jm2TbHn8sYd"

#: A credential no request can carry, in a header or in a URL.
UNUSABLE = {
    "line break inside": f"key-{MIDDLE}\n{MIDDLE}-tail",
    "line break at the end": f"key-{MIDDLE}-tail\n",
    "carriage return": f"key-{MIDDLE}\r\n-tail",
    "null": f"key-{MIDDLE}\x00-tail",
    "control character": f"key-{MIDDLE}\x01-tail",
    "typographic quote": f"\u201ckey-{MIDDLE}\u201d",
    "space at the end": f"key-{MIDDLE} ",
    "no-break space": f"key-{MIDDLE}\u00a0tail",
    "lone surrogate": f"key-{MIDDLE}\ud800tail",
}
REFUSED = "credential_invalid"

OK_BODY = b'{"messages":[{"id":"m1"}],"key":{"id":"m1"},"id":"up1"}'


def _answer(body: bytes = OK_BODY, status: bytes = b"200 OK") -> bytes:
    return (b"HTTP/1.1 " + status + b"\r\ncontent-type: application/json\r\ncontent-length: "
            + str(len(body)).encode() + b"\r\n\r\n" + body)


@pytest.fixture
def wire(monkeypatch):
    """Real client, real transport, real pool; the socket is an in-process stream that always answers
    ``answer``. Returns the function that sets it."""
    state = {"answer": _answer()}

    def transport() -> httpx.AsyncHTTPTransport:
        real = httpx.AsyncHTTPTransport(verify=net._shared_ssl_context() or True)
        assert net.install_backend(real, httpcore.AsyncMockBackend([state["answer"]] * 4))
        return real

    def factory(*args, **kwargs):
        # Assignment, not ``setdefault``: ``build_async_client`` always supplies a transport.
        kwargs["transport"] = transport()
        return _REAL_ASYNC_CLIENT(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", factory)

    async def no_wait(_seconds):
        return None

    from cogno_gateway import retry, telegram
    monkeypatch.setattr(retry, "_sleep", no_wait)
    monkeypatch.setattr(telegram, "asyncio", SimpleNamespace(sleep=no_wait))

    def set_answer(body: bytes = OK_BODY, status: bytes = b"200 OK") -> None:
        state["answer"] = _answer(body, status)

    return set_answer


@pytest.fixture
def lines(caplog):
    """Every record of every logger, the client's own included, with the root at DEBUG."""
    for name in (None, "cogno_gateway", "httpx", "httpcore"):
        caplog.set_level(logging.DEBUG, logger=name)
    return caplog


# ── the check ─────────────────────────────────────────────────────────────────

def _record_surfaces(record: logging.LogRecord) -> str:
    """Everything a handler can print of a record, the traceback included."""
    trace = "".join(traceback.format_exception(*record.exc_info)) if record.exc_info else ""
    return "\n".join((record.getMessage(), repr(record.args), record.exc_text or "", trace))


def _raised_surfaces(exc: BaseException) -> str:
    """Everything a caller can reach from an exception: its text, its arguments, its traceback, and the
    same of each one it keeps, printed under it (``__cause__``) or only kept (``__context__``)."""
    found: list[str] = []
    seen: list[BaseException] = []
    queue: "list[BaseException | None]" = [exc]
    while queue:
        each = queue.pop()
        if each is None or each in seen:
            continue
        seen.append(each)
        queue += [each.__cause__, each.__context__]
        # the source lines of a traceback are this file's, and they name the constant, never its value
        found += [str(each), repr(each), repr(each.args),
                  "".join(traceback.format_exception(type(each), each, each.__traceback__))]
    return "\n".join(found)


def _assert_clean(*texts: str) -> None:
    for text in texts:
        assert MIDDLE not in text


# ── the calls ─────────────────────────────────────────────────────────────────

def _cloud(key: str) -> WhatsAppCloudChannel:
    return WhatsAppCloudChannel(ChannelConfig(token=key, instance="10203", secret="s"))


def _evolution(key: str) -> EvolutionChannel:
    return EvolutionChannel(ChannelConfig(token=key, base_url="http://evo.invalid",
                                          instance="inst-a", secret="s"))


def _telegram(key: str) -> TelegramChannel:
    return TelegramChannel(ChannelConfig(token=key, secret="s"))


MESSAGES = {
    "text": OutboundMessage(text="oi"),
    "reaction": OutboundMessage(reaction=Reaction("👍", "7")),
    "audio": OutboundMessage(audio=b"OPUS", audio_format="ogg"),
    "media": OutboundMessage(media=[MediaRef(url="http://x.invalid/a.pdf")]),
}
WITH_A_POLL = {**MESSAGES, "poll": OutboundMessage(poll=Poll("Qual turno?", ("A", "B")))}

SENDS = ([("cloud", _cloud, kind, m) for kind, m in MESSAGES.items()]
         + [("evolution", _evolution, kind, m) for kind, m in WITH_A_POLL.items()]
         + [("telegram", _telegram, kind, m) for kind, m in WITH_A_POLL.items()])


@pytest.mark.parametrize("shape", list(UNUSABLE))
@pytest.mark.parametrize("build,message", [(b, m) for _, b, _, m in SENDS],
                         ids=[f"{name}-{kind}" for name, _, kind, _ in SENDS])
async def test_a_send_no_request_can_carry_the_key_of_is_refused_by_a_code(wire, lines, build, message,
                                                                          shape):
    result = await build(UNUSABLE[shape]).send("42", message)

    assert (result.ok, result.message_ids, result.error) == (False, [], REFUSED)
    failed = [r.getMessage() for r in lines.records if "event=send_failed" in r.getMessage()]
    assert len(failed) == 1 and failed[0].endswith("sent=0 error=CredentialError status=none")
    assert [r for r in lines.records if r.name.startswith("httpcore.http11")] == []    # nothing was sent
    _assert_clean(repr(result), *map(_record_surfaces, lines.records))


@pytest.mark.parametrize("build", [_cloud, _evolution, _telegram], ids=["cloud", "evolution", "telegram"])
async def test_the_same_rig_sends_with_a_key_a_request_can_carry(wire, lines, build):
    """Control: what failed above is the key, not the rig, and the client's loggers do write there."""
    result = await build(f"73:key-{MIDDLE}-tail").send("42", OutboundMessage(text="oi"))
    assert (result.ok, result.error) == (True, "")
    assert {r.name for r in lines.records} >= {"httpx", "httpcore.connection", "httpcore.http11"}


def _guarded_cloud(key: str):
    async def resolver(host, port):
        return ["1.1.1.1"]

    guard = OutboundGuard(resolver=resolver, own_urls=())
    cls = guard.guarded_channel_class(WhatsAppCloudChannel, public_only=True)
    return cls(ChannelConfig(token=key, instance="10203", secret="s",
                             base_url="https://graph.example.com/v1"))


def _provisioner(key: str) -> EvolutionWhatsAppProvisioner:
    return EvolutionWhatsAppProvisioner(base_url="http://evo.invalid", api_key=key)


def _registrar() -> TelegramWebhookRegistrar:
    return TelegramWebhookRegistrar(webhook_base="https://host.invalid")


RAISING = {
    "cloud fetch_media": lambda key: _cloud(key).fetch_media(MediaRef(ref="r1")),
    "guarded cloud fetch_media": lambda key: _guarded_cloud(key).fetch_media(MediaRef(ref="r1")),
    "evolution fetch_media": lambda key: _evolution(key).fetch_media(MediaRef(ref="r1")),
    "provisioner connect": lambda key: _provisioner(key).connect("acme"),
    "provisioner probe": lambda key: _provisioner(key).probe("acme"),
    "provisioner status": lambda key: _provisioner(key).status("acme"),
    "provisioner disconnect": lambda key: _provisioner(key).disconnect("acme"),
    "telegram fetch_media": lambda key: _telegram(key).fetch_media(MediaRef(ref="r1")),
    "webhook reader": lambda key: http_info_reader()(key),
}


@pytest.mark.parametrize("shape", list(UNUSABLE))
@pytest.mark.parametrize("call", list(RAISING))
async def test_a_call_that_raises_never_quotes_the_key(wire, lines, call, shape):
    """The class a caller catches is one of httpx's, the message is the code, and neither the exception
    nor any other it keeps holds the key."""
    with pytest.raises(httpx.LocalProtocolError) as caught:
        await RAISING[call](UNUSABLE[shape])

    assert (type(caught.value), str(caught.value)) == (credential.CredentialError, REFUSED)
    _assert_clean(_raised_surfaces(caught.value), *map(_record_surfaces, lines.records))


SWALLOWING = {
    "send_typing": (lambda key: _evolution(key).send_typing("contact-1"), False),
    "group_info": (lambda key: _evolution(key).group_info("room-1"), ((), (), "")),
    "telegram send_typing": (lambda key: _telegram(key).send_typing("42"), False),
    "telegram getMe": (lambda key: _telegram(key).reads_all_group_messages(), None),
    "register": (lambda key: _registrar().register(token=key, webhook_key="w", secret="s"),
                 (False, REFUSED)),
    "unregister": (lambda key: _registrar().unregister(token=key), (False, REFUSED)),
    "bot_username": (lambda key: _registrar().bot_username(token=key), ""),
    "registrar getMe": (lambda key: _registrar().reads_all_group_messages(token=key), None),
}


@pytest.mark.parametrize("shape", list(UNUSABLE))
@pytest.mark.parametrize("call", list(SWALLOWING))
async def test_a_call_that_never_raises_still_does_not(wire, lines, call, shape):
    run, nothing = SWALLOWING[call]
    assert await run(UNUSABLE[shape]) == nothing
    assert [r for r in lines.records if "error=CredentialError" in r.getMessage()]
    _assert_clean(*map(_record_surfaces, lines.records))


async def test_an_empty_key_is_refused_before_there_is_a_request(wire, lines):
    """An adapter is not built without one; a provisioner is, and a configuration can be emptied."""
    channel = _cloud("key-plain")
    channel._cfg.token = ""
    assert (await channel.send("42", OutboundMessage(text="oi"))).error == REFUSED
    for call in (_provisioner("").probe("acme"), http_info_reader()("")):
        with pytest.raises(credential.CredentialError):
            await call
    assert [r for r in lines.records if r.name.startswith("httpcore.http11")] == []


# ── what a request can carry ──────────────────────────────────────────────────

async def test_what_is_accepted_goes_out_as_it_is_written(wire, lines):
    """The two readings are held to the client: whatever character they accept, the client takes it and
    writes it unchanged, so no accepted credential ends in the refusal they exist to come before."""
    chars = [chr(n) for n in range(0x180)] + ["\u2028", "\u201c", "\ud800", "\udfff", "\U0001f600"]
    in_header = "".join(c for c in chars if _accepts(credential.header_credential, f"a{c}b"))
    in_path = "".join(c for c in chars if _accepts(credential.path_credential, f"a{c}b"))
    assert in_header == "".join(map(chr, range(0x20, 0x7f)))
    assert set(in_path) == set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~!$&'()*+,;=:@")

    url = f"https://x.invalid/bot{credential.path_credential(in_path)}/getMe"
    assert httpx.URL(url).raw_path == f"/bot{in_path}/getMe".encode()
    async with httpx.AsyncClient() as client:
        sent = await client.get(url, headers={"apikey": credential.header_credential(f"a{in_header}b")})
    assert sent.request.headers["apikey"] == f"a{in_header}b"


def _accepts(read, value: str) -> bool:
    try:
        return read(value) == value
    except credential.CredentialError:
        return False


@pytest.mark.parametrize("read,value,said", [
    (credential.path_credential, "73:abc", "73:abc"),
    (credential.path_credential, "73%3Aabc", "73%3Aabc"),
    (credential.path_credential, "73:abc/test", "73:abc/test"),
    (credential.path_credential, "73:abc/../x", None),
    (credential.path_credential, "73:abc%zz", None),
    (credential.path_credential, "", None),
    (credential.path_credential, None, None),
    (credential.header_credential, " key", None),
    (credential.header_credential, "a key", "a key"),
    (credential.header_credential, "   ", None),
    (credential.header_credential, None, None),
], ids=["token", "escaped token", "test server", "another path", "no escape", "empty token", "no token",
        "space first", "space inside", "blank", "no key"])
def test_the_edges_of_what_is_accepted(read, value, said):
    if said is not None:
        assert read(value) == said
        return
    with pytest.raises(credential.CredentialError) as refused:
        read(value)
    assert refused.value.args == (REFUSED,)


def test_the_refusal_says_the_code_whatever_it_is_built_with():
    assert credential.header_credential("k", scheme="Bearer") == "Bearer k"
    assert str(credential.CredentialError(MIDDLE)) == REFUSED
    assert failure.failure_detail(credential.CredentialError(), token=TOKEN) == REFUSED
    assert type(failure.without_text(credential.CredentialError())) is credential.CredentialError


# ── an answer that says no: the status and the class, and nothing of the request or the body ──

@pytest.mark.parametrize("build", [_cloud, _evolution], ids=["cloud", "evolution"])
async def test_a_refused_send_names_the_status_and_not_the_body(wire, lines, build):
    wire(f'{{"error":"bad key {MIDDLE}"}}'.encode(), b"401 Unauthorized")
    result = await build("key-plain").send("contact-1", OutboundMessage(text="oi"))

    assert (result.ok, result.error) == (False, "401 HTTPStatusError")
    assert [r for r in lines.records if r.getMessage().endswith("error=HTTPStatusError status=401")]
    _assert_clean(repr(result), *map(_record_surfaces, lines.records))


TOKEN = f"7310468259:{MIDDLE}"


@pytest.mark.parametrize("call", [
    lambda: _telegram(TOKEN).fetch_media(MediaRef(ref="r1")),
    lambda: _evolution("key-plain").fetch_media(MediaRef(ref="r1")),
    lambda: _cloud("key-plain").fetch_media(MediaRef(ref="r1")),
], ids=["telegram", "evolution", "cloud"])
async def test_a_refused_download_keeps_its_class_and_status_for_the_caller(wire, call):
    """Telegram's token is in the URL, and httpx writes the URL into the message of this exception.
    What a caller reads off it is unchanged: the class, ``response.status_code``. The one it stands in
    for is not kept behind it."""
    wire(b"{}", b"404 Not Found")
    with pytest.raises(httpx.HTTPStatusError) as caught:
        await call()
    assert caught.value.response.status_code == 404
    assert str(caught.value) == "404 HTTPStatusError"
    assert (caught.value.__cause__, caught.value.__context__) == (None, None)
    _assert_clean(_raised_surfaces(caught.value))


async def test_the_webhook_reader_never_quotes_the_url(wire):
    """A transport error that names the URL, planted: httpx does not write one today."""
    class Client:
        async def get(self, url):
            raise httpx.ConnectError(f"connection to {url} failed")

    with pytest.raises(httpx.ConnectError) as caught:
        await http_info_reader(client=Client())(TOKEN)
    assert str(caught.value) == "ConnectError"
    assert (caught.value.__cause__, caught.value.__context__) == (None, None)
    _assert_clean(_raised_surfaces(caught.value))


# ── an answer that repeats the address: the bot token is in it ────────────────

def _url_of(token: str) -> str:
    """The address as the client writes it on the wire."""
    return str(httpx.URL(f"https://api.telegram.org/bot{token}/setWebhook"))


#: How whoever answers may write the address it was asked at.
ECHOES = {
    "as it was asked": _url_of,
    "decoded": lambda token: f"https://api.telegram.org/bot{token}/setWebhook",
    "encoded whole": lambda token: quote(_url_of(token), safe=""),
    "encoded twice": lambda token: quote(quote(_url_of(token), safe=""), safe=""),
    "escaped for a page": lambda token: html.escape(f"/bot{token}/setWebhook"),
    "escaped for JSON": lambda token: json.dumps(f"/bot{token}/setWebhook"),
    "the token alone": lambda token: f"token {token} revoked",
    "cut before the method": lambda token: _url_of(token).rsplit("/", 1)[0],
}


@pytest.mark.parametrize("echo", list(ECHOES))
@pytest.mark.parametrize("call,event", [
    (lambda: _registrar().register(token=TOKEN, webhook_key="w", secret="s"), "telegram_setwebhook_failed"),
    (lambda: _registrar().unregister(token=TOKEN), "telegram_deletewebhook_failed"),
], ids=["register", "unregister"])
async def test_a_registration_refused_with_the_address_in_its_words(wire, caplog, call, event, echo):
    said = ECHOES[echo](TOKEN)
    wire(json.dumps({"ok": False, "description": f"Bad Request: no route {said}"}).encode(),
         b"400 Bad Request")
    caplog.set_level(logging.DEBUG, logger="cogno_gateway")
    ok, reason = await call()

    assert ok is False and reason.startswith("Bad Request: no route ") and "[token]" in reason
    (line,) = [r.getMessage() for r in caplog.records if f"event={event}" in r.getMessage()]
    assert line.endswith("status=400") and "no route" not in line
    _assert_clean(reason, *map(_record_surfaces, caplog.records))


async def test_the_providers_own_words_reach_the_admin_whole(wire):
    """Control: what is masked is the address, and nothing else of the reason."""
    words = "Bad Request: bad webhook: the bot was blocked, see https://host.invalid/bots/faq"
    wire(json.dumps({"ok": False, "description": words}).encode(), b"400 Bad Request")
    assert await _registrar().register(token=TOKEN, webhook_key="w", secret="s") == (
        False, words.replace("/bots/", "/bot[token]/"))
    wire(b'{"ok":false}', b"404 Not Found")
    assert await _registrar().unregister(token=TOKEN) == (False, "HTTP 404")
    wire(b'{"ok":true,"result":true}')
    assert await _registrar().register(token=TOKEN, webhook_key="w", secret="s") == (True, "")


#: Tokens that hold what a URL, a page or a JSON text writes some other way.
ODD_TOKENS = {
    "a plain one": TOKEN,
    "a space": f"73:PLANTED {MIDDLE} x",
    "a no-break space": f"73:PLANTED\u00a0{MIDDLE}",
    "a double quote": f'73:"{MIDDLE}"',
    "a single quote": f"73:'{MIDDLE}'",
    "a typographic quote": f"73:\u201c{MIDDLE}\u201d",
    "an ampersand": f"73:&{MIDDLE}<",
    "an accent": f"73:\u00e9{MIDDLE}",
    "a percent": f"73%3A{MIDDLE}",
}


@pytest.mark.parametrize("echo", list(ECHOES))
@pytest.mark.parametrize("shape", list(ODD_TOKENS))
def test_the_reason_never_holds_the_token_whatever_it_is_made_of(shape, echo):
    token = ODD_TOKENS[shape]
    request = httpx.Request("POST", "https://x.invalid")
    for body in (ECHOES[echo](token), f"<p>no route {ECHOES[echo](token)} here</p>"):
        response = httpx.Response(502, text=body, request=request)
        said = failure.failure_detail(httpx.HTTPStatusError("x", request=request, response=response),
                                      token=token)
        assert said.startswith("502 ") and "[token]" in said
        _assert_clean(said)


def test_the_place_of_the_token_is_masked_when_its_value_is_not_known():
    """A character nobody thought of, written some other way, is still between ``/bot`` and ``/``."""
    for shown in (f"/bot73:{MIDDLE}/getMe", f"/bot73:\u2026{MIDDLE} x/sendPhoto now", f"/BOT73:{MIDDLE}",
                  f"%2Fbot73%3A{MIDDLE}%2FgetMe", f"/file/bot73:{MIDDLE}/photos/a.jpg"):
        for token in (TOKEN.replace(MIDDLE, "another"), ""):
            assert "[token]" in failure.redact_token(f"no route {shown}", token)
            _assert_clean(failure.redact_token(f"no route {shown}", token))
    assert failure.redact_token(f"token 73:{MIDDLE} revoked", f"73%3a{MIDDLE}") == "token [token] revoked"
    kept = "Forbidden: bot was blocked by the user, a robot or a bottle"
    assert failure.redact_token(kept, TOKEN) == kept


@pytest.mark.parametrize("odd", ["\ud800", "\udfff", "\udc80", "\U0001f600", "\x00", "\\", "(", "["])
def test_masking_never_raises_whatever_the_token_holds(odd):
    token = f"73:{MIDDLE}{odd}{MIDDLE}"
    for text in (f"no route /bot{token}/getMe", f"token {token} revoked", json.dumps(token)):
        assert "[token]" in failure.redact_token(text, token)
        _assert_clean(failure.redact_token(text, token))
    assert failure.failure_detail(httpx.ReadTimeout(""), token=token) == "ReadTimeout"


# ── the helper ────────────────────────────────────────────────────────────────

def test_the_family_walk_is_the_one_message_repeated():
    """The families an address walk tried are this package's own words, in a closed shape. A message
    that only starts like it is somebody else's."""
    walk = str(net._exhausted([(net.IPV6, httpx.ConnectTimeout("x")), (net.IPV4, OSError("y"))]))
    assert walk == "ip_family_exhausted (ipv6: ConnectTimeout; ipv4: OSError)"
    assert failure.failure_detail(httpx.ConnectError(walk)) == walk
    assert failure.failure_detail(httpx.ConnectError(str(net._exhausted([])))) == str(
        net._exhausted([]))
    for other in (f"{walk} {MIDDLE}", f"ip_family_exhausted ({MIDDLE})", f"{MIDDLE} {walk}", ""):
        assert failure.failure_detail(httpx.ConnectError(other)) == "ConnectError"


@pytest.mark.parametrize("status,said", [
    (503, "503"), (None, "none"), (MIDDLE, "none"), (True, "none"), (b"500", "none")],
    ids=["integer", "absent", "text", "boolean", "bytes"])
def test_a_status_is_an_integer_or_it_is_none(status, said):
    exc = RuntimeError("x")
    exc.response = SimpleNamespace(status_code=status)       # type: ignore[attr-defined]
    assert failure.failure_status(exc) == said
    assert failure.failure_detail(exc) == ("RuntimeError" if said == "none" else "503 RuntimeError")


def test_the_replacement_keeps_what_a_caller_reads_and_drops_every_text():
    request = httpx.Request("GET", f"https://x.invalid/{MIDDLE}")
    response = httpx.Response(429, headers={"retry-after": "3"}, request=request)
    original = httpx.HTTPStatusError(f"boom {MIDDLE}", request=request, response=response)
    original.__dict__["__notes__"] = [f"note {MIDDLE}"]

    clean = failure.without_text(original)

    assert type(clean) is httpx.HTTPStatusError
    assert (clean.request, clean.response) == (request, response)
    assert clean.args == ("429 HTTPStatusError",)
    _assert_clean(_raised_surfaces(clean))


def _kinds():
    class Needy(RuntimeError):
        def __new__(cls, key):
            return super().__new__(cls)

        def __init__(self, key):
            super().__init__(key)

    class Spoken(RuntimeError):
        def __str__(self):
            return f"refused {self.key}"

    class Worded(RuntimeError):
        """Writes its message out of what every instance of the class has."""

        def __str__(self):
            return f"refused {MIDDLE}"
    spoken = Spoken("x")
    spoken.key = MIDDLE
    return {"needs its arguments": (Needy(MIDDLE), RuntimeError), "writes its own": (Worded(), RuntimeError),
            "writes an attribute": (spoken, RuntimeError), "a key": (KeyError(MIDDLE), KeyError),
            "a document": (json.JSONDecodeError("bad", MIDDLE, 0), json.JSONDecodeError)}


@pytest.mark.parametrize("name", list(_kinds()))
def test_a_failure_of_any_class_is_repeated_without_a_word_of_it(name):
    """The same helper for what is not a call: a hook of the host, a store."""
    original, kind = _kinds()[name]
    clean = failure.without_text(original)
    assert type(clean) is kind and type(original).__name__ in str(clean)
    assert MIDDLE not in _raised_surfaces(clean) and MIDDLE not in str(vars(clean))


def test_the_check_sees_a_planted_key(caplog):
    """Control: each surface the assertions above read is one a leak would show on."""
    log = logging.getLogger("cogno_gateway.planted")
    with caplog.at_level(logging.DEBUG, logger="cogno_gateway"):
        log.warning("failed: %s", f"b'Bearer {MIDDLE}'")
        try:
            raise ValueError(MIDDLE)
        except ValueError:
            log.warning("failed", exc_info=True)
        log.warning("failed %s", SimpleNamespace(key=MIDDLE))
    assert [MIDDLE in _record_surfaces(r) for r in caplog.records] == [True, True, True]

    def chained(cut: bool) -> BaseException:
        try:
            try:
                raise ValueError(MIDDLE)
            except ValueError as inner:
                if cut:
                    raise RuntimeError("call failed") from None
                raise RuntimeError("call failed") from inner
        except RuntimeError as outer:
            return outer

    def replaced() -> BaseException:
        try:
            raise ValueError(MIDDLE)
        except ValueError:
            pass
        return RuntimeError("call failed")

    assert MIDDLE in _raised_surfaces(chained(cut=False))
    assert MIDDLE in _raised_surfaces(chained(cut=True))        # ``from None`` hides it; it is still kept
    assert MIDDLE not in _raised_surfaces(replaced())


async def test_the_check_sees_the_clients_own_trace(wire, lines):
    """Control: the client's loggers are read too. Given a header it refuses, its trace has the value."""
    async with httpx.AsyncClient() as client:
        with pytest.raises(httpx.LocalProtocolError):
            await client.get("https://x.invalid", headers={"apikey": f"key-{MIDDLE}\n"})
    assert [r.name for r in lines.records if MIDDLE in _record_surfaces(r)] == ["httpcore.http11"]
