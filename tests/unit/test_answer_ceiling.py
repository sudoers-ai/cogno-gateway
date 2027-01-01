"""How much of an answer is read, and what becomes of a message whose answer was not.

The client, the transport, the pool and the HTTP parser are the real ones. Only the socket is replaced, by a
line that hands over scripted bytes and counts how many were taken of it: a double of the client would hide
what the stack under this package does with an answer by itself.

The ceiling of bytes is lowered for most cases, so an answer over it is small. The number itself is held by
the largest media file a host is handed.
"""

from __future__ import annotations

import base64
import gzip
import json
import logging
import random
import re
import socket
import tracemalloc
import zlib
from pathlib import Path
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
    SendResult,
    TelegramChannel,
    WhatsAppCloudChannel,
    net,
    retry,
    telegram,
)
from cogno_gateway.failure import failure_status
from cogno_gateway.net import AnswerReadError, FamilyFallbackTransport, build_async_client
from cogno_gateway.relay.delivery import DeliveryState, may_have_arrived, state_of, state_of_failure

MIB = 1024 * 1024
CEILING = 100_000
PIECE = 65_536
ADDRESS = "http://files.invalid/one"


class Line(httpcore.AsyncNetworkStream):
    """One connection. It hands over ``parts`` one at a time, each ``seconds`` after the one before."""

    def __init__(self, parts, clock, seconds):
        self._parts, self._clock, self._seconds = iter(parts), clock, seconds
        self.sent, self.taken, self.closed = b"", 0, False

    async def read(self, max_bytes, timeout=None):
        part = next(self._parts, b"")
        self.taken += len(part)
        self._clock.now += self._seconds
        return part

    async def write(self, buffer, timeout=None):
        self.sent += buffer

    async def aclose(self):
        self.closed = True

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        return self

    def get_extra_info(self, info):
        return None


def answer(body=b"", *, coding=None, status="200 OK", piece=PIECE):
    """The parts of one answer, its head first."""
    named = "" if coding is None else f"content-encoding: {coding}\r\n"
    yield (f"HTTP/1.1 {status}\r\ncontent-type: application/json\r\nconnection: close\r\n{named}"
           f"content-length: {len(body)}\r\n\r\n").encode()
    for start in range(0, len(body), piece):
        yield body[start:start + piece]


@pytest.fixture
def rig(monkeypatch):
    """Each connection this package opens is a :class:`Line` over the next of ``answers``. No name is looked
    up, no socket is opened and no retry waits."""
    it = SimpleNamespace(answers=[], lines=[], clock=SimpleNamespace(now=1000.0), seconds=0.0)

    async def resolve(host, port):
        return [(int(socket.AF_INET), "192.0.2.1")]

    async def open_line(address, port, timeout=None, local_address=None, socket_options=None):
        it.lines.append(Line(it.answers.pop(0), it.clock, it.seconds))
        return it.lines[-1]

    async def no_wait(_seconds):
        return None

    monkeypatch.setattr(net, "resolve_addresses", resolve)
    monkeypatch.setattr(net, "_open_tcp", open_line)
    monkeypatch.setattr(net, "_now", lambda: it.clock.now)
    monkeypatch.setattr(retry, "_sleep", no_wait)
    monkeypatch.setattr(telegram, "asyncio", SimpleNamespace(sleep=no_wait))
    return it


@pytest.fixture
def low(monkeypatch):
    monkeypatch.setattr(net, "MAX_ANSWER_BYTES", CEILING)


@pytest.fixture
def lines(caplog):
    caplog.set_level(logging.DEBUG, logger="cogno_gateway.net")
    return lambda: [(r.levelname, r.getMessage()) for r in caplog.records if "answer_not_read" in r.getMessage()]


async def read(**headers) -> httpx.Response:
    async with build_async_client(timeout=5.0) as client:
        return await client.get(ADDRESS, headers={k.replace("_", "-"): v for k, v in headers.items()})


async def not_read() -> AnswerReadError:
    with pytest.raises(AnswerReadError) as caught:
        await read()
    return caught.value


def noise(size: int) -> bytes:
    return random.Random(size).randbytes(size)


PACK = {"plain": (None, bytes), "gzip": ("gzip", gzip.compress)}


# ── the numbers ───────────────────────────────────────────────────────────────
async def test_the_largest_file_a_host_is_handed_is_read(rig):
    """16 MiB, in base64, in the JSON a provider puts it in: two thirds of the ceiling."""
    file = noise(16 * MIB)
    body = b'{"base64": "' + base64.b64encode(file) + b'"}'
    assert len(body) == 22_369_638 and net.MAX_ANSWER_BYTES == 32 * MIB and net.MAX_ANSWER_SECONDS == 300.0
    rig.answers.append(answer(body))
    channel = EvolutionChannel(ChannelConfig(token="k", base_url="http://evo.invalid", instance="i", secret="s"))
    assert await channel.fetch_media(MediaRef(ref="m1", mime="image/jpeg")) == file


# ── bytes ─────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("size", [0, 1, CEILING - 1, CEILING],
                         ids=["nothing", "a byte", "one under", "the ceiling"])
@pytest.mark.parametrize("packed", list(PACK))
async def test_an_answer_up_to_the_ceiling_is_read_to_its_end(rig, low, lines, packed, size):
    coding, pack = PACK[packed]
    rig.answers.append(answer(pack(bytes(size)), coding=coding, piece=1000))
    got = await read()
    assert (got.status_code, got.content) == (200, bytes(size)) and lines() == []


@pytest.mark.parametrize("packed, body, came", [
    ("plain", bytes(CEILING + 1), 100_001),
    ("plain", bytes(100 * CEILING), 2 * PIECE),
    ("gzip", bytes(CEILING + 1), None),
    ("gzip", bytes(100 * CEILING), None),
    ("gzip", noise(CEILING), None),
], ids=["one over", "far over", "one over when opened", "far over when opened", "over before it is opened"])
async def test_a_longer_answer_is_not_read(rig, low, lines, packed, body, came):
    coding, pack = PACK[packed]
    sent = pack(body)
    rig.answers.append(answer(sent, coding=coding))
    await not_read()
    line, = rig.lines
    assert line.closed and line.taken <= 200 + CEILING + PIECE
    came = came if came is not None else min(len(sent), 2 * PIECE)
    assert lines() == [("WARNING", f"event=answer_not_read reason=bytes status=200 bytes={came}")]


@pytest.mark.parametrize("size, whole", [(CEILING, True), (CEILING + 2, False)], ids=["the ceiling", "over"])
async def test_the_opened_bytes_are_added_up_over_the_pieces(rig, low, size, whole):
    """The ceiling is over the whole answer, and not over one piece of it."""
    digits = noise(size // 2).hex().encode()
    sent = gzip.compress(digits)
    assert len(digits) == size and len(sent) < 0.7 * CEILING
    rig.answers.append(answer(sent, coding="gzip", piece=1000))
    if whole:
        assert (await read()).content == digits
    else:
        await not_read()


async def test_the_connection_is_closed_at_once(rig, low):
    """And not when the client is, which may live as long as the process."""
    rig.answers.append(answer(bytes(10 * CEILING)))
    async with build_async_client(timeout=5.0) as client:
        with pytest.raises(AnswerReadError):
            await client.get(ADDRESS)
        assert rig.lines[0].closed


async def test_memory_stays_near_the_ceiling_while_an_answer_is_opened(rig, monkeypatch):
    """A megabyte of ceiling, and never more than a few in memory."""
    monkeypatch.setattr(net, "MAX_ANSWER_BYTES", MIB)
    rig.answers.append(answer(gzip.compress(bytes(64 * MIB)), coding="gzip"))
    tracemalloc.start()
    try:
        await not_read()
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 8 * MIB


async def test_the_bytes_that_came_are_counted_too(rig, low, lines):
    """The ceiling is over what arrives as well as over what is opened."""
    short = gzip.compress(b"{}")
    rig.answers += [answer(short + bytes(1000), coding="gzip"), answer(short + bytes(10 * CEILING), coding="gzip")]
    assert (await read()).content == b"{}" and lines() == []
    await not_read()
    assert [text.split()[1] for _, text in lines()] == ["reason=bytes"]


# ── seconds ───────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("packed", list(PACK))
async def test_an_answer_may_take_so_many_seconds_and_not_one_more(rig, lines, packed):
    coding, pack = PACK[packed]
    body = pack(noise(3000))
    rig.seconds = 10.0
    rig.answers += [answer(body, coding=coding, piece=-(-len(body) // 30)),
                    answer(body, coding=coding, piece=-(-len(body) // 31))]
    assert (await read()).content == noise(3000) and lines() == []
    await not_read()
    assert lines() == [("WARNING", f"event=answer_not_read reason=seconds status=200 bytes={len(body)}")]
    assert rig.lines[1].closed


async def test_the_ceiling_of_seconds_is_over_the_whole_answer(rig, lines):
    rig.seconds = 10.0
    rig.answers.append(answer(bytes(5000), piece=1))
    await not_read()
    assert lines() == [("WARNING", "event=answer_not_read reason=seconds status=200 bytes=31")]


# ── what it comes in ──────────────────────────────────────────────────────────
@pytest.mark.parametrize("asked, sent", [(None, "gzip"), ("br, zstd", "gzip"), ("identity", "identity"),
                                         ("Identity", "Identity")], ids=["nothing", "others", "plain", "Plain"])
async def test_an_answer_is_asked_for_in_gzip_or_plain(rig, asked, sent):
    rig.answers.append(answer(b"{}"))
    await read(**({} if asked is None else {"accept_encoding": asked}))
    written = rig.lines[0].sent.decode().split("\r\n")
    assert [line.split(":", 1)[1].strip() for line in written if line.lower().startswith("accept-encoding")] == [sent]


@pytest.mark.parametrize("coding", ["gzip", "GZIP", " gzip ", "identity, gzip", "a-word, gzip"])
async def test_gzip_is_opened_however_it_is_named(rig, coding):
    rig.answers.append(answer(gzip.compress(b'{"ok": true}'), coding=coding))
    got = await read()
    assert got.json() == {"ok": True} and "content-encoding" not in got.headers


@pytest.mark.parametrize("coding", [None, "", "identity", "a-word", "x-gzip"])
async def test_an_answer_in_no_coding_is_given_as_it_came(rig, coding):
    body = gzip.compress(b"{}")
    rig.answers.append(answer(body, coding=coding))
    assert (await read()).content == body


@pytest.mark.parametrize("coding", ["deflate", "br", "zstd", "gzip, gzip", "gzip, br", "Deflate", "zstd, identity"])
async def test_an_answer_in_a_coding_nobody_asked_for_is_not_read(rig, lines, coding):
    """Not even when it is a gzip after all: nothing of it is opened."""
    body = gzip.compress(b"{}")
    rig.answers.append(answer(body, coding=coding))
    await not_read()
    assert lines() == [("WARNING", f"event=answer_not_read reason=encoding status=200 bytes={len(body)}")]


async def test_gzip_that_is_not_gzip_is_not_read(rig, lines):
    """An answer is taken for gzip only when it reads as one from its first byte to its last."""
    broken = gzip.compress(noise(5000))[:-8] + bytes(8)
    rig.answers += [answer(b"not a gzip", coding="gzip"), answer(broken, coding="gzip", piece=500)]
    for _ in range(2):
        await not_read()
    assert [text.split()[1:] for _, text in lines()] == [
        ["reason=encoding", "status=200", f"bytes={size}"] for size in (10, len(broken))]


async def test_a_gzip_ends_where_it_says_and_one_cut_short_gives_what_came(rig):
    """What follows its end, another gzip included, is not the answer."""
    one = gzip.compress(b"{}")
    rig.answers += [answer(one + gzip.compress(b"[]"), coding="gzip"), answer(one + b"more", coding="gzip", piece=7),
                    answer(gzip.compress(noise(5000))[:3000], coding="gzip", piece=7)]
    assert [(await read()).content for _ in range(2)] == [b"{}", b"{}"]
    begun = (await read()).content
    assert len(begun) > 2000 and noise(5000).startswith(begun)


@pytest.mark.parametrize("piece", [1, 7, 1000, PIECE])
@pytest.mark.parametrize("coding, sent", [
    (None, b""), (None, b"{}"), (None, noise(5000)), ("gzip", b""), ("gzip", gzip.compress(b"")),
    ("gzip", gzip.compress(b"{}")), ("gzip", gzip.compress(noise(5000))), ("gzip", gzip.compress(bytes(300_000)))],
    ids=["nothing", "json", "noise", "gzip of nothing sent", "gzip of nothing", "gzip json", "gzip noise",
         "gzip zeros"])
async def test_what_is_read_is_what_the_client_reads_by_itself(rig, coding, sent, piece):
    """Under the ceilings nothing changed: the same answer over httpx's own transport gives the same bytes."""
    rig.answers.append(answer(sent, coding=coding, piece=piece, status="418 I'm a teapot"))
    got = await read()
    stock = httpx.AsyncHTTPTransport(verify=net._shared_ssl_context() or True)
    assert net.install_backend(stock, httpcore.AsyncMockBackend(list(answer(
        sent, coding=coding, piece=piece, status="418 I'm a teapot"))))
    async with httpx.AsyncClient(transport=stock) as client:
        alone = await client.get(ADDRESS)
    headers = {name: value for name, value in alone.headers.items() if (name, value) != ("content-encoding", "gzip")}
    assert (got.status_code, got.reason_phrase, got.content, dict(got.headers)) == (
        alone.status_code, alone.reason_phrase, alone.content, headers)


async def test_a_stream_is_bounded_as_well(rig, low):
    """A caller that reads piece by piece gets the pieces under the ceiling, opened, and then the error."""
    rig.answers += [answer(gzip.compress(b"{}"), coding="gzip"), answer(bytes(10 * CEILING), piece=1000)]
    async with httpx.AsyncClient(transport=FamilyFallbackTransport()) as client:
        async with client.stream("GET", ADDRESS) as got:
            assert [piece async for piece in got.aiter_raw()] == [b"{}"]
        given = 0
        with pytest.raises(AnswerReadError):
            async with client.stream("GET", ADDRESS) as got:
                async for piece in got.aiter_raw():
                    given += len(piece)
    assert given == CEILING and rig.lines[1].closed


# ── a message whose answer was not read ───────────────────────────────────────
CHANNELS = {
    "evolution": (EvolutionChannel(ChannelConfig(token="k", base_url="http://evo.invalid", instance="i", secret="s")),
                  "5500000000000"),
    "whatsapp_cloud": (WhatsAppCloudChannel(ChannelConfig(token="k", instance="10203", secret="s")), "5500000000000"),
    "telegram": (TelegramChannel(ChannelConfig(token="1:k", secret="s")), "42"),
}
SAID = json.dumps({"ok": True, "result": {"message_id": 1}, "key": {"id": "m1"}, "messages": [{"id": "m1"}]}).encode()
#: Answers that are not read to their end, one for each reason.
NOT_READ = {
    "too long": lambda status: answer(SAID + b" " * CEILING, status=status),
    "opens into too much": lambda status: answer(gzip.compress(SAID + b" " * CEILING), coding="gzip", status=status),
    "another coding": lambda status: answer(zlib.compress(SAID), coding="deflate", status=status),
    "not gzip": lambda status: answer(SAID, coding="gzip", status=status),
    "too slow": lambda status: answer(SAID, piece=1, status=status),
}


@pytest.mark.parametrize("status", ["200 OK", "400 Bad Request", "429 Too Many Requests", "503 Service Unavailable"],
                         ids=["200", "400", "429", "503"])
@pytest.mark.parametrize("why", list(NOT_READ))
@pytest.mark.parametrize("name", list(CHANNELS))
async def test_a_message_whose_answer_was_not_read_may_have_arrived_and_is_sent_once(rig, low, name, why, status):
    """Whatever the status: who answered was not heard to the end, and a second message cannot be taken back."""
    channel, recipient = CHANNELS[name]
    rig.seconds = 10.0 if why == "too slow" else 0.0
    rig.answers += [NOT_READ[why](status) for _ in range(5)]
    result = await channel.send(recipient, OutboundMessage(text="hello"))
    assert result == SendResult(ok=False, message_ids=[], error="AnswerReadError")
    assert may_have_arrived(result) is True and state_of(result) is DeliveryState.UNKNOWN
    assert [line.sent.split(b" ", 1)[0] for line in rig.lines] == [b"POST"]


async def test_a_poll_whose_answer_was_not_read_is_sent_once(rig, low):
    rig.answers += [NOT_READ["too long"]("200 OK") for _ in range(5)]
    result = await CHANNELS["telegram"][0].send("42", OutboundMessage(text="", poll=Poll("Which?", ["a", "b"])))
    assert result.error == "AnswerReadError" and state_of(result) is DeliveryState.UNKNOWN and len(rig.lines) == 1


@pytest.mark.parametrize("name, calls", [("evolution", 3), ("whatsapp_cloud", 3), ("telegram", 1)])
async def test_an_answer_that_is_read_still_decides(rig, low, name, calls):
    """The control: the same message, with answers that end. A refusal is a refusal and is not in doubt."""
    channel, recipient = CHANNELS[name]
    rig.answers += [answer(SAID)]
    assert (await channel.send(recipient, OutboundMessage(text="hello"))).ok is True and len(rig.lines) == 1
    rig.answers += [answer(b"{}", status="503 Service Unavailable") for _ in range(5)]
    refused = await channel.send(recipient, OutboundMessage(text="hello"))
    assert refused.error.startswith("503 ") and state_of(refused) is DeliveryState.NOT_SENT
    assert len(rig.lines) == 1 + calls


#: The errors of the HTTP stack that the three tests below cover, and a plain close.
CUT = {"falls": httpcore.ReadError, "goes quiet": httpcore.ReadTimeout, "is closed": None}
HALF = len(SAID) // 2


def cut(how, status="200 OK", body=SAID):
    """An answer that has begun and is not read to its end."""
    parts = answer(body, status=status, piece=HALF)
    yield next(parts)
    yield next(parts)
    if CUT[how] is not None:
        raise CUT[how]("")


@pytest.mark.parametrize("status", ["200 OK", "400 Bad Request", "503 Service Unavailable"], ids=["200", "400", "503"])
@pytest.mark.parametrize("how", list(CUT))
@pytest.mark.parametrize("name", list(CHANNELS))
async def test_a_message_whose_answer_was_cut_is_sent_once(rig, lines, name, how, status):
    """Once an answer has begun, one request is all there is, and the message may have arrived."""
    channel, recipient = CHANNELS[name]
    rig.answers += [cut(how, status), *(answer(SAID) for _ in range(4))]
    result = await channel.send(recipient, OutboundMessage(text="hello"))
    assert result == SendResult(ok=False, message_ids=[], error="AnswerReadError")
    assert state_of(result) is DeliveryState.UNKNOWN and len(rig.lines) == 1
    assert lines() == [("WARNING", f"event=answer_not_read reason=cut status={status[:3]} bytes={HALF}")]


@pytest.mark.parametrize("name, calls", [("evolution", 1), ("whatsapp_cloud", 1), ("telegram", 2)])
@pytest.mark.parametrize("how", list(CUT))
async def test_a_message_with_no_answer_at_all_is_tried_as_before(rig, lines, name, calls, how):
    """The control: no answer has begun. Only Telegram's adapter tries once more."""
    def silent():
        if CUT[how] is not None:
            raise CUT[how]("")
        yield b""

    channel, recipient = CHANNELS[name]
    rig.answers += [silent(), *(answer(SAID) for _ in range(4))]
    result = await channel.send(recipient, OutboundMessage(text="hello"))
    assert result.ok is (calls == 2) and len(rig.lines) == calls and lines() == []
    assert state_of(result) is (DeliveryState.SENT if calls == 2 else DeliveryState.UNKNOWN)


@pytest.mark.parametrize("how, kind", [("falls", httpx.ReadError), ("goes quiet", httpx.ReadTimeout),
                                       ("is closed", httpx.RemoteProtocolError)])
async def test_what_only_asks_keeps_the_error_of_the_client(rig, lines, how, kind):
    """A caller that tells a timeout from the rest still does."""
    rig.answers.append(cut(how))
    with pytest.raises(kind):
        await read()
    assert lines() == [] and rig.lines[0].closed


@pytest.mark.parametrize("name", list(CHANNELS))
async def test_a_file_whose_answer_was_not_read_raises_and_says_nothing_of_the_request(rig, low, name):
    rig.answers += [NOT_READ["too long"]("200 OK")]
    with pytest.raises(AnswerReadError) as caught:
        await CHANNELS[name][0].fetch_media(MediaRef(ref="m1", mime="image/jpeg"))
    assert str(caught.value) == "AnswerReadError" and failure_status(caught.value) == "none"
    assert state_of(caught.value) is DeliveryState.UNKNOWN
    assert state_of_failure(type(caught.value), failure_status(caught.value)) is DeliveryState.UNKNOWN


def test_the_class_says_that_the_request_went_out():
    """``SendResult.error`` is this name, and a host may know a lost answer by the word in it."""
    assert issubclass(AnswerReadError, httpx.RequestError)
    assert not issubclass(AnswerReadError, httpx.TransportError)
    assert "ReadError" in AnswerReadError.__name__
    assert not hasattr(AnswerReadError("", request=httpx.Request("GET", ADDRESS)), "response")


def test_the_line_is_in_the_catalogue():
    root = Path(__file__).resolve().parents[2]
    reasons = set(re.findall(r'_not_read\("([a-z]+)"', Path(net.__file__).read_text(encoding="utf-8")))
    assert reasons == {"bytes", "seconds", "encoding", "cut"}
    entry, = re.findall(r"^- .*?event=answer_not_read.*?(?=^- |\Z)", (root / "LOGGING.md").read_text(encoding="utf-8"),
                        re.M | re.S)
    assert all(f"`{reason}`" in entry for reason in reasons)
