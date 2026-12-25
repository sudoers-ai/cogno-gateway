"""No failed provider call reports the credential it was made with: not in a log record, not in an
exception that reaches the caller, not in a returned field.

An HTTP client's own exception may quote the request it could not make. So the failure here is the
CLIENT's: the real ``httpx.AsyncClient`` over its real transport and connection pool, with only the
network under them replaced by an in-process stream. A test double that raises an error of its own
could only show the text its author thought of.

Every case drives one provider call with a planted credential the client refuses, and looks for the
middle of that credential on every surface a handler or a caller can print. Controls keep the absence
honest: the call must have failed, by the client's hand, with the class that says so; a good credential
over the same rig sends; and the check itself must see a planted value on each surface.
"""

from __future__ import annotations

import logging
import traceback
from types import SimpleNamespace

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
from cogno_gateway import failure, net
from cogno_gateway.outbound_address import OutboundGuard
from cogno_gateway.provisioning import EvolutionWhatsAppProvisioner
from cogno_gateway.telegram_webhook_sweep import http_info_reader

_REAL_ASYNC_CLIENT = httpx.AsyncClient

#: Planted, never a real credential. ``MIDDLE`` is what a leak would show, whatever surrounds it.
MIDDLE = "PLANTEDqZr4w9Jm2TbHn8sYd"

#: A credential no header can carry, and the class of the failure it ends in.
UNUSABLE = {
    "line break inside": (f"key-{MIDDLE}\n{MIDDLE}-tail", "LocalProtocolError"),
    "line break at the end": (f"key-{MIDDLE}-tail\n", "LocalProtocolError"),
    "carriage return": (f"key-{MIDDLE}\r\n-tail", "LocalProtocolError"),
    "control character": (f"key-{MIDDLE}\x00-tail", "LocalProtocolError"),
    "typographic quote": (f"\u201ckey-{MIDDLE}\u201d", "UnicodeEncodeError"),
}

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
        real = httpx.AsyncHTTPTransport()
        assert net.install_backend(real, httpcore.AsyncMockBackend([state["answer"]] * 4))
        return real

    def factory(*args, **kwargs):
        # Assignment, not ``setdefault``: ``build_async_client`` always supplies a transport.
        kwargs["transport"] = transport()
        return _REAL_ASYNC_CLIENT(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", factory)

    async def no_wait(_seconds):
        return None

    from cogno_gateway import retry
    monkeypatch.setattr(retry, "_sleep", no_wait)

    def set_answer(body: bytes = OK_BODY, status: bytes = b"200 OK") -> None:
        state["answer"] = _answer(body, status)

    return set_answer


# ── the check ─────────────────────────────────────────────────────────────────

def _record_surfaces(record: logging.LogRecord) -> str:
    """Everything a handler can print of a record, the traceback included."""
    trace = "".join(traceback.format_exception(*record.exc_info)) if record.exc_info else ""
    return "\n".join((record.getMessage(), repr(record.args), record.exc_text or "", trace))


def _raised_surfaces(exc: BaseException) -> str:
    """Everything a caller can print of an exception: its text, its arguments, its traceback with the
    chain Python prints under it."""
    trace = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    # the source lines of a traceback are this file's, and they name the constant, never its value
    return "\n".join((str(exc), repr(exc), repr(exc.args), trace))


def _assert_clean(*texts: str) -> None:
    for text in texts:
        assert MIDDLE not in text


# ── the calls ─────────────────────────────────────────────────────────────────

def _cloud(key: str) -> WhatsAppCloudChannel:
    return WhatsAppCloudChannel(ChannelConfig(token=key, instance="10203", secret="s"))


def _evolution(key: str) -> EvolutionChannel:
    return EvolutionChannel(ChannelConfig(token=key, base_url="http://evo.invalid",
                                          instance="inst-a", secret="s"))


MESSAGES = {
    "text": OutboundMessage(text="oi"),
    "reaction": OutboundMessage(reaction=Reaction("👍", "7")),
    "audio": OutboundMessage(audio=b"OPUS", audio_format="ogg"),
    "media": OutboundMessage(media=[MediaRef(url="http://x.invalid/a.pdf")]),
}
EVOLUTION_MESSAGES = {**MESSAGES, "poll": OutboundMessage(poll=Poll("Qual turno?", ("A", "B")))}

SENDS = ([("cloud", _cloud, kind, m) for kind, m in MESSAGES.items()]
         + [("evolution", _evolution, kind, m) for kind, m in EVOLUTION_MESSAGES.items()])


@pytest.mark.parametrize("shape", list(UNUSABLE))
@pytest.mark.parametrize("build,message", [(b, m) for _, b, _, m in SENDS],
                         ids=[f"{name}-{kind}" for name, _, kind, _ in SENDS])
async def test_a_failed_send_reports_the_class_and_never_the_key(wire, caplog, build, message, shape):
    key, cls = UNUSABLE[shape]
    caplog.set_level(logging.DEBUG, logger="cogno_gateway")
    result = await build(key).send("contact-1", message)

    assert (result.ok, result.error) == (False, cls)
    failed = [r.getMessage() for r in caplog.records if "event=send_failed" in r.getMessage()]
    assert len(failed) == 1 and failed[0].endswith(f"error={cls} status=none")
    _assert_clean(repr(result), *map(_record_surfaces, caplog.records))


@pytest.mark.parametrize("build", [_cloud, _evolution], ids=["cloud", "evolution"])
async def test_the_same_rig_sends_with_a_key_a_header_can_carry(wire, caplog, build):
    """Control: what failed above is the key, not the rig."""
    result = await build(f"key-{MIDDLE}-tail").send("contact-1", OutboundMessage(text="oi"))
    assert (result.ok, result.message_ids, result.error) == (True, ["m1"], "")


def _guarded_cloud(key: str):
    async def resolver(host, port):
        return ["1.1.1.1"]

    guard = OutboundGuard(resolver=resolver, own_urls=())
    cls = guard.guarded_channel_class(WhatsAppCloudChannel, public_only=True)
    return cls(ChannelConfig(token=key, instance="10203", secret="s",
                             base_url="https://graph.example.com/v1"))


def _provisioner(key: str) -> EvolutionWhatsAppProvisioner:
    return EvolutionWhatsAppProvisioner(base_url="http://evo.invalid", api_key=key)


RAISING = {
    "cloud fetch_media": lambda key: _cloud(key).fetch_media(MediaRef(ref="r1")),
    "guarded cloud fetch_media": lambda key: _guarded_cloud(key).fetch_media(MediaRef(ref="r1")),
    "evolution fetch_media": lambda key: _evolution(key).fetch_media(MediaRef(ref="r1")),
    "provisioner connect": lambda key: _provisioner(key).connect("acme"),
    "provisioner probe": lambda key: _provisioner(key).probe("acme"),
    "provisioner status": lambda key: _provisioner(key).status("acme"),
    "provisioner disconnect": lambda key: _provisioner(key).disconnect("acme"),
}


@pytest.mark.parametrize("shape", list(UNUSABLE))
@pytest.mark.parametrize("call", list(RAISING))
async def test_a_call_that_raises_never_quotes_the_key(wire, caplog, call, shape):
    """The class a caller catches is still httpx's, and neither the message, nor the arguments, nor
    the chain a traceback prints holds the key."""
    key, cls = UNUSABLE[shape]
    caplog.set_level(logging.DEBUG, logger="cogno_gateway")
    with pytest.raises(httpx.LocalProtocolError) as caught:
        await RAISING[call](key)

    assert str(caught.value) == cls
    _assert_clean(_raised_surfaces(caught.value), *map(_record_surfaces, caplog.records))


SWALLOWING = {
    "send_typing": (lambda key: _evolution(key).send_typing("contact-1"), False),
    "group_info": (lambda key: _evolution(key).group_info("room-1"), ((), (), "")),
}


@pytest.mark.parametrize("shape", list(UNUSABLE))
@pytest.mark.parametrize("call", list(SWALLOWING))
async def test_a_call_that_never_raises_still_does_not(wire, caplog, call, shape):
    key, cls = UNUSABLE[shape]
    run, nothing = SWALLOWING[call]
    caplog.set_level(logging.DEBUG, logger="cogno_gateway")
    assert await run(key) == nothing
    assert [r for r in caplog.records if f"error={cls}" in r.getMessage()]
    _assert_clean(*map(_record_surfaces, caplog.records))


# ── an answer that says no: the status and the class, and nothing of the request or the body ──

@pytest.mark.parametrize("build", [_cloud, _evolution], ids=["cloud", "evolution"])
async def test_a_refused_send_names_the_status_and_not_the_body(wire, caplog, build):
    wire(f'{{"error":"bad key {MIDDLE}"}}'.encode(), b"401 Unauthorized")
    caplog.set_level(logging.DEBUG, logger="cogno_gateway")
    result = await build("key-plain").send("contact-1", OutboundMessage(text="oi"))

    assert (result.ok, result.error) == (False, "401 HTTPStatusError")
    assert [r for r in caplog.records if r.getMessage().endswith("error=HTTPStatusError status=401")]
    _assert_clean(repr(result), *map(_record_surfaces, caplog.records))


TOKEN = f"7310468259:{MIDDLE}"


@pytest.mark.parametrize("call", [
    lambda: TelegramChannel(ChannelConfig(token=TOKEN, secret="s")).fetch_media(MediaRef(ref="r1")),
    lambda: _evolution("key-plain").fetch_media(MediaRef(ref="r1")),
    lambda: _cloud("key-plain").fetch_media(MediaRef(ref="r1")),
], ids=["telegram", "evolution", "cloud"])
async def test_a_refused_download_keeps_its_class_and_status_for_the_caller(wire, call):
    """Telegram's token is in the URL, and httpx writes the URL into the message of this exception.
    What a caller reads off it is unchanged: the class, ``response.status_code``."""
    wire(b"{}", b"404 Not Found")
    with pytest.raises(httpx.HTTPStatusError) as caught:
        await call()
    assert caught.value.response.status_code == 404
    assert str(caught.value) == "404 HTTPStatusError"
    _assert_clean(_raised_surfaces(caught.value))


async def test_the_webhook_reader_never_quotes_the_url(wire):
    """A transport error that names the URL, planted: httpx does not write one today."""
    class Client:
        async def get(self, url):
            raise httpx.ConnectError(f"connection to {url} failed")

    with pytest.raises(httpx.ConnectError) as caught:
        await http_info_reader(client=Client())(TOKEN)
    assert str(caught.value) == "ConnectError"
    _assert_clean(_raised_surfaces(caught.value))


# ── a Telegram token the URL refuses is a failed send, like any other ─────────

async def test_a_telegram_token_no_url_can_carry_is_a_failed_send(wire, caplog):
    channel = TelegramChannel(ChannelConfig(token=f"7310468259:{MIDDLE}\n", secret="s"))
    caplog.set_level(logging.DEBUG, logger="cogno_gateway")
    for message in (OutboundMessage(text="oi"), OutboundMessage(poll=Poll("Qual?", ("A", "B")))):
        result = await channel.send("42", message)
        assert (result.ok, result.error) == (False, "InvalidURL")
    assert await channel.send_typing("42") is False
    _assert_clean(*map(_record_surfaces, caplog.records))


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

    assert MIDDLE in _raised_surfaces(chained(cut=False))
    assert MIDDLE not in _raised_surfaces(chained(cut=True))
