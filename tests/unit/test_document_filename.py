"""A document keeps its file name, both ways, and its caption on Telegram.

**Outbound, Evolution.** Without a ``fileName`` the server names the file after a fragment of the
media URL and, because it reads the MIME type from that name's extension, labels it with an invalid
type. So a DOCUMENT body always carries one: the host's ``MediaRef.filename``, or a default built
from the MIME. An IMAGE body never does — it stays byte-identical.

**Inbound, Evolution.** The ``fileName`` a person's document arrives with reaches
``MediaRef.filename``, as it already did on the other channels.

``httpx`` is mocked: nothing is sent. URLs are synthetic and the names are invented.
"""

import json

import pytest

from cogno_gateway import (
    ChannelConfig,
    EvolutionChannel,
    MediaRef,
    MessageKind,
    OutboundMessage,
    TelegramChannel,
)
from tests.conftest import FakeResponse, body_of

_URL = "https://media.example.invalid/m/abc123"
_TO = "5511@s.whatsapp.net"
_DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def _evo():
    return EvolutionChannel(ChannelConfig(base_url="http://evo:8080/", token="K", instance="i1"))


async def _evo_body(fake_httpx, media):
    fake_httpx.routes = {"/sendMedia/": FakeResponse({"key": {"id": "DOC1"}})}
    res = await _evo().send(_TO, OutboundMessage(media=[media]))
    assert res.ok
    return body_of([c for c in fake_httpx.calls if "/sendMedia/" in c["url"]][0])


# ── outbound: the document carries a name ────────────────────────────────────
async def test_document_carries_the_hosts_file_name(fake_httpx):
    body = await _evo_body(fake_httpx, MediaRef(
        url=_URL, mime="application/pdf", caption="Here it is", filename="Invented report.pdf"))
    assert body == {"number": "5511", "media": _URL, "mediatype": "document",
                    "caption": "Here it is", "fileName": "Invented report.pdf"}


@pytest.mark.parametrize("mime, url, expected", [
    ("application/pdf", _URL, "documento.pdf"),
    ("Application/PDF; charset=binary", _URL, "documento.pdf"),
    (_DOCX, _URL, "documento.docx"),
    ("text/csv", _URL, "documento.csv"),
    # no MIME: the extension the URL shows, when it is a known one
    ("", "https://media.example.invalid/sheet.XLSX?token=a.b", "documento.xlsx"),
    # nothing says what it is: an extension that resolves to a valid, generic type
    ("", _URL, "documento.bin"),
    ("application/x-unheard-of", _URL, "documento.bin"),
])
async def test_document_without_a_name_gets_a_default_for_its_type(fake_httpx, mime, url, expected):
    body = await _evo_body(fake_httpx, MediaRef(url=url, mime=mime))
    assert body["fileName"] == expected


@pytest.mark.parametrize("filename, expected", [
    ("Invented report", "Invented report.pdf"),        # the server reads the TYPE from the name
    ("Invented report v1.2", "Invented report v1.2.pdf"),
    ("  Invented report.pdf ", "Invented report.pdf"),
    ("   ", "documento.pdf"),
    ("Invented report.PDF", "Invented report.PDF"),    # a name with an extension goes untouched
    ("notes.md", "notes.md"),
])
async def test_a_name_without_an_extension_gets_the_one_of_its_type(fake_httpx, filename, expected):
    body = await _evo_body(fake_httpx, MediaRef(
        url=_URL, mime="application/pdf", filename=filename))
    assert body["fileName"] == expected


# ── control: the image body does not move by a byte ──────────────────────────
@pytest.mark.parametrize("filename", ["", "chart.png"])
async def test_image_body_is_byte_identical(fake_httpx, filename):
    body = await _evo_body(fake_httpx, MediaRef(
        url=_URL, mime="image/png", caption="A chart", filename=filename))
    assert json.dumps(body) == (
        '{"number": "5511", "media": "https://media.example.invalid/m/abc123", '
        '"mediatype": "image", "caption": "A chart"}')


# ── inbound: the received name reaches the MediaRef ──────────────────────────
def _upsert(sub, *, from_me=False, mtype="documentMessage"):
    return {"event": "messages.upsert",
            "data": {"key": {"remoteJid": _TO, "fromMe": from_me, "id": "IN1"},
                     "messageType": mtype, "message": {mtype: sub}}}


def _parse(sub, *, from_me=False, mtype="documentMessage"):
    payload = _upsert(sub, from_me=from_me, mtype=mtype)
    return _evo().parse_own_message(payload) if from_me else _evo().parse_inbound(payload)


@pytest.mark.parametrize("from_me", [False, True])
def test_received_document_name_reaches_the_media_ref(from_me):
    msg = _parse({"mimetype": "application/pdf", "url": "https://x.invalid/f.enc",
                  "caption": "see this", "fileName": "Invented contract.pdf"}, from_me=from_me)
    assert msg.kind is MessageKind.DOCUMENT and msg.text == "see this"
    assert msg.media == MediaRef(ref="IN1", mime="application/pdf",
                                 url="https://x.invalid/f.enc", filename="Invented contract.pdf")


@pytest.mark.parametrize("from_me", [False, True])
@pytest.mark.parametrize("sub", [{}, {"fileName": None}, {"fileName": 7}, {"fileName": ["a"]}])
def test_a_missing_or_malformed_name_is_empty(sub, from_me):
    assert _parse({"mimetype": "application/pdf", **sub}, from_me=from_me).media.filename == ""


def test_an_image_without_a_name_is_unchanged():
    msg = _parse({"mimetype": "image/jpeg", "url": "https://x.invalid/p"}, mtype="imageMessage")
    assert msg.media == MediaRef(ref="IN1", mime="image/jpeg", url="https://x.invalid/p")


# ── Telegram: a document carries its caption ─────────────────────────────────
@pytest.mark.parametrize("caption", ["Here it is", ""])
async def test_telegram_document_carries_its_caption(fake_httpx, caption):
    await TelegramChannel(ChannelConfig(token="BOT123")).send("42", OutboundMessage(
        media=[MediaRef(url=_URL, mime="application/pdf", caption=caption)]))
    body = body_of([c for c in fake_httpx.calls if "/sendDocument" in c["url"]][0])
    expected = {"chat_id": "42", "document": _URL}
    assert body == ({**expected, "caption": caption} if caption else expected)


# ── outbound: a name somebody else wrote is cleaned first ────────────────────
@pytest.mark.parametrize("filename, expected", [
    ("../../etc/x.pdf", "x.pdf"),
    ("C:\\tmp\\x.pdf", "x.pdf"),
    ("/srv/files/Invented report", "Invented report.pdf"),   # the extension rule still follows
    ("folder/", "documento.pdf"),
    ("Invented\r\n report\x00\x1b\x7f.pdf", "Invented report.pdf"),
    ("Invented report.pdf\n", "Invented report.pdf"),
    ("Invented\u2028 \u202efdp.exe.pdf", "Invented fdp.exe.pdf"),   # line separator, bidi override
    ("Invented\ud800 report.pdf", "Invented report.pdf"),    # a lone surrogate cannot be encoded
    (" ..Invented report.pdf. ", "Invented report.pdf"),
    (" \t\n ", "documento.pdf"),
    ("...", "documento.pdf"),
    (".pdf", "documento.pdf"),
    ("../.pdf", "documento.pdf"),
    ("a" * 200 + ".docx", "a" * 115 + ".docx"),
    ("a" * 200, "a" * 116 + ".pdf"),
])
async def test_the_name_is_cleaned(fake_httpx, filename, expected):
    body = await _evo_body(fake_httpx, MediaRef(
        url=_URL, mime="application/pdf", filename=filename))
    assert body["fileName"] == expected
    assert len(body["fileName"]) <= 120


@pytest.mark.parametrize("filename", [
    "Relatório de março – versão final (2).pdf",
    "a" * 116 + ".pdf",
])
async def test_an_ordinary_name_goes_out_as_it_is(fake_httpx, filename):
    body = await _evo_body(fake_httpx, MediaRef(
        url=_URL, mime="application/pdf", filename=filename))
    assert body["fileName"] == filename
