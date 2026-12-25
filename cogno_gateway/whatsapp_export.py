"""
cogno_gateway.whatsapp_export — read the file WhatsApp writes when a person exports a conversation.

The adapters read messages as they arrive; this reads the ones that came before. PURE: bytes in, an
:class:`Export` out. No network, no log, nothing written to disk, and nothing imported but the
standard library, so the file also runs alone, loaded by its path. What to do with the messages (who
a name is, what is kept) is the host's.

The file is UNTRUSTED data: anybody's words, handed over by a person who may not have read them.

**The container.** A ``.txt``, or a ``.zip`` holding exactly one conversation ``.txt`` (an iPhone
always sends a zip). The zip is read in memory: nothing is extracted, the name of an entry is never
used as a path, an entry whose name climbs out of the archive is not a candidate, only the ``.txt``
is opened, and the read stops at the ceiling whatever size the archive declares.

**The lines.** A message starts at a HEADER (a date and a time) and every line without one continues
it. Android writes ``24/12/2026 09:15 - Name: text``; iPhone ``[24/12/2026, 09:15:32] Name: text``;
both in the phone's own order of day and month, with 24 hours or AM/PM.

**Day and month** are decided ONCE, by the whole file (:func:`_date_order`), never by one line. A file
that does not settle it is refused with :data:`DATE_ORDER_UNKNOWN`: nothing here guesses.

**A header inside a message.** Somebody pastes a stretch of another conversation, and its lines look
like messages of other people; or a message arrives late, and its header is older than the ones above
it. A header that breaks the order of the file by more than :data:`ORDER_SLACK` (:func:`_in_order`) is
no message. With a sender («Name: ») it ENDS the message above, and its lines are left out and
counted. With no sender (a dated line of an agenda) it is text of the message it is in.

**What the file does not prove.** Who wrote a line. A header that FITS the order cannot be told from a
real one and is read under the name it gives, and the file is a plain text its sender can edit. What
stays is the longest run in the order of time: ``backdated`` and ``left_out`` say how much did not, and
a file where that is a lot is one to ask about before it is used.

A refusal is :class:`ExportRefused` with a closed ``code`` and never a word of the file.
"""

from __future__ import annotations

import io
import re
import struct
import zipfile
import zlib
from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo
from typing import Optional

#: What is accepted, in one place.
MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_TEXT_BYTES = 10 * 1024 * 1024
MAX_LINES = 400_000
MAX_MESSAGES = 40_000
MAX_ZIP_ENTRIES = 2_000
#: How many times its compressed size the ``.txt`` may open to (prose is 3 to 10), asked only of a
#: text over :data:`ZIP_RATIO_FLOOR_BYTES`: a short and repetitive one is not an attack.
MAX_ZIP_RATIO = 100
ZIP_RATIO_FLOOR_BYTES = 1024 * 1024
MAX_NAME_CHARS = 60
#: What WhatsApp writes before the name of a sender who is not in the phone book of whoever exported:
#: the display name that person chose. It stays in the name, so nobody passes for the one it copies.
CHOSEN_MARK = "~"
#: The years a message may have: from the app's first one to the last a year of two digits can say.
FIRST_YEAR, LAST_YEAR = 2009, 2099
#: How far back a header may be and still be a message (a phone's clock, a message sent late).
ORDER_SLACK = timedelta(minutes=10)

# ── the closed refusals ──────────────────────────────────────────────────────────────────────────
FILE_TOO_LARGE = "file_too_large"
TOO_MANY_MESSAGES = "too_many_messages"
BAD_ZIP = "bad_zip"
NOT_AN_EXPORT = "not_an_export"
DATE_ORDER_UNKNOWN = "date_order_unknown"

DAY_FIRST = "dmy"
MONTH_FIRST = "mdy"
DATE_ORDERS = (DAY_FIRST, MONTH_FIRST)


class ExportRefused(Exception):
    """The file is not read. ``code`` is one of the closed words above, and it is all there is."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ExportLine:
    """One message: its place among the messages of the file, who (the name the file gives), when
    (a timestamp) and what they wrote. ``repr`` leaves the words and the name out."""

    n: int
    name: str
    at: float
    text: str

    def __repr__(self) -> str:
        return f"ExportLine(n={self.n})"


@dataclass(frozen=True)
class Export:
    """What a file holds. ``messages`` is every message it has; ``lines`` only those a person wrote
    in words, so ``messages == len(lines) + system + media + deleted + empty``. ``names`` are the
    senders of ``lines`` in the order they first speak, with how many each wrote. ``omitted`` counts
    the messages that carried a file, ``media`` those of them with no words, and ``senders`` everybody
    who sent anything, a file included. ``backdated`` are the
    headers out of order (the module docstring), ``left_out`` the lines that left with the ones that
    have a sender, and ``unrecognised`` the continuation lines that
    start like a date and are no header this module knows: a number there says look at the file."""

    lines: "tuple[ExportLine, ...]"
    names: "tuple[tuple[str, int], ...]"
    date_order: str
    first: float
    last: float
    messages: int
    system: int
    omitted: int
    media: int
    deleted: int
    empty: int
    senders: int
    continuations: int
    backdated: int
    left_out: int
    unrecognised: int

    def __repr__(self) -> str:
        return f"Export(messages={self.messages}, names={len(self.names)})"


# ── the container ────────────────────────────────────────────────────────────────────────────────

def _is_conversation(info: "zipfile.ZipInfo") -> bool:
    parts = info.filename.replace("\\", "/").split("/")
    return (not info.is_dir() and parts[-1].lower().endswith(".txt")
            and not parts[-1].startswith("._") and "__MACOSX" not in parts
            and ".." not in parts and parts[0] != "" and ":" not in parts[0])


def _text_of_zip(data: bytes) -> bytes:
    # counted on the raw bytes, before the library builds an object per entry
    if data.count(b"PK\x01\x02") > MAX_ZIP_ENTRIES:
        raise ExportRefused(BAD_ZIP)
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            found = [i for i in archive.infolist() if _is_conversation(i)]
            named = [i for i in found if i.filename.rsplit("/", 1)[-1] == "_chat.txt"]
            found = named or found             # beside a `.txt` somebody sent to the group
            if len(found) != 1:
                raise ExportRefused(BAD_ZIP)
            info = found[0]
            if info.flag_bits & 0x1 or info.compress_type not in (zipfile.ZIP_STORED,
                                                                  zipfile.ZIP_DEFLATED):
                raise ExportRefused(BAD_ZIP)
            with archive.open(info) as handle:
                text = handle.read(MAX_TEXT_BYTES + 1)
    except (zipfile.BadZipFile, zipfile.LargeZipFile, zlib.error, struct.error, EOFError, OSError,
            RuntimeError, NotImplementedError, ValueError, OverflowError):
        raise ExportRefused(BAD_ZIP) from None
    if len(text) > ZIP_RATIO_FLOOR_BYTES and len(text) > MAX_ZIP_RATIO * max(info.compress_size, 1):
        raise ExportRefused(BAD_ZIP)
    return text


def _text_of(data: bytes) -> str:
    if len(data) > MAX_FILE_BYTES:
        raise ExportRefused(FILE_TOO_LARGE)
    raw = _text_of_zip(data) if data[:4] in (b"PK\x03\x04", b"PK\x05\x06") else data
    if len(raw) > MAX_TEXT_BYTES or raw.count(b"\n") > MAX_LINES:
        raise ExportRefused(TOO_MANY_MESSAGES)
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ExportRefused(NOT_AN_EXPORT) from None


# ── the lines ────────────────────────────────────────────────────────────────────────────────────

#: The invisible marks WhatsApp writes around names, notices and mentions.
_MARKS = "\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\ufeff"
_DROP = {ord(c): None for c in _MARKS}
_DROP.update({c: None for c in range(32) if chr(c) not in "\n\t"})
_DROP[127] = None

_WHEN = (r"(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{4}|\d{2}),?[ \u00a0\u202f]{1,2}"
         r"(\d{1,2}):(\d{2})(?::(\d{2}))?(?:[ \u00a0\u202f]?([AaPp])\.?[ \u00a0\u202f]?[Mm]\.?)?")
_HEADER = re.compile(rf"[{_MARKS}]*(?:\[{_WHEN}\][ \u00a0\u202f]|{_WHEN} - )")
_DATED = re.compile(rf"[{_MARKS}\[]*\d{{1,4}}[/.\-]\d{{1,2}}[/.\-]\d{{1,4}}\D{{1,3}}\d{{1,2}}:\d{{2}}")

#: What stands for a file, whole or beside its caption. Closed: the two languages of the exports.
_MEDIA = re.compile(
    r"<(?:media omitted|m[ií]dia oculta|arquivo de m[ií]dia oculto)>"
    r"|^(?:image|video|audio|sticker|gif|document|contact card|video note) omitted\b"
    r"|^(?:imagem ocultada|v[ií]deo ocultado|[aá]udio ocultado|figurinha omitida|gif omitido"
    r"|documento omitido|cart[aã]o do contato omitido|mensagem de v[ií]deo omitida)\b"
    r"|<(?:attached|anexado): [^<>\n]{1,200}>"
    r"|^[^\n]{1,200}\.\w{2,5} \((?:file attached|arquivo anexado)\)", re.IGNORECASE)
_DELETED = re.compile(
    r"(?:this message was deleted|you deleted this message|(?:esta )?mensagem (?:foi )?apagada"
    r"|esta mensagem foi apagada|voc[eê] apagou esta mensagem|essa mensagem foi apagada)\.?",
    re.IGNORECASE)
_EDITED = re.compile(r"<(?:this message was edited|mensagem editada|esta mensagem foi editada)>\Z",
                     re.IGNORECASE)


@dataclass
class _Head:
    """A line with the shape of a header: its two date fields as written, the rest of the date and
    where its text starts."""

    line: int
    a: int
    b: int
    year: int
    hour: int
    minute: int
    second: int
    body: int
    bracket: bool
    when: "datetime" = datetime.min


def _head(line: str, i: int) -> "Optional[_Head]":
    m = _HEADER.match(line)
    if m is None:
        return None
    bracket = m.group(1) is not None
    a, b, year, hour, minute, second, half = m.groups()[:7] if bracket else m.groups()[7:]
    h = int(hour)
    if half:
        if not 1 <= h <= 12:
            return None
        h = h % 12 + (12 if half in "Pp" else 0)
    y = int(year)
    return _Head(line=i, a=int(a), b=int(b), year=y + 2000 if y < 100 else y, hour=h,
                 minute=int(minute), second=int(second or 0), body=m.end(), bracket=bracket)


def _when(head: _Head, order: str) -> "Optional[datetime]":
    if not FIRST_YEAR <= head.year <= LAST_YEAR:
        return None
    day, month = (head.a, head.b) if order == DAY_FIRST else (head.b, head.a)
    try:
        return datetime(head.year, month, day, head.hour, head.minute, head.second)
    except ValueError:
        return None


def _messages(heads: "list[_Head]", order: str) -> "list[_Head]":
    """The headers that are messages when the file is read in ``order``, each with its time."""
    dated: "list[_Head]" = []
    for h in heads:
        when = _when(h, order)
        if when is not None:
            h.when = when
            dated.append(h)
    return _in_order(dated)


def _date_order(heads: "list[_Head]", asked: str) -> str:
    """The order of day and month of the WHOLE file: the one that leaves more of its headers in the
    order of time (a day over 12 read as a month is no date, and a wrong month goes back). A single
    header never decides, because one pasted from another phone may be it: the two orders must be
    apart by more than one, unless the other reads nothing at all. A file that does not settle it
    takes ``asked``, the answer of whoever sent it, or is refused."""
    kept = {order: len(_messages(heads, order)) for order in DATE_ORDERS}
    most, least = max(kept.values()), min(kept.values())
    if not most:
        raise ExportRefused(NOT_AN_EXPORT)
    if not least or most - least > 1:
        return next(order for order in DATE_ORDERS if kept[order] == most)
    if all(h.a == h.b for h in heads):
        return DAY_FIRST                       # the same date either way
    if asked in DATE_ORDERS:
        return asked
    raise ExportRefused(DATE_ORDER_UNKNOWN)


def _in_order(heads: "list[_Head]") -> "list[_Head]":
    """The headers that are messages. The longest run that never goes back in time is the spine of
    the file; a header off it stays when it is within :data:`ORDER_SLACK` of the spine around it.
    One pasted line cannot move the spine, whether its date is in the past or in the future. The
    first header is a message by itself: a file starts with one, so nothing is older than it."""
    heads = [h for h in heads if h.when >= heads[0].when - ORDER_SLACK]
    tails: "list[datetime]" = []
    at_tail: "list[int]" = []
    before: "list[int]" = []
    for i, h in enumerate(heads):
        k = bisect_right(tails, h.when)
        before.append(at_tail[k - 1] if k else -1)
        if k == len(tails):
            tails.append(h.when)
            at_tail.append(i)
        else:
            tails[k] = h.when
            at_tail[k] = i
    spine: "set[int]" = set()
    i = at_tail[-1] if at_tail else -1
    while i >= 0:
        spine.add(i)
        i = before[i]
    ceiling: "list[datetime]" = [datetime.max] * len(heads)    # the next one on the spine
    nxt = datetime.max
    for i in range(len(heads) - 1, -1, -1):
        ceiling[i] = nxt
        if i in spine:
            nxt = heads[i].when
    out: "list[_Head]" = []
    floor = datetime.min
    for i, h in enumerate(heads):
        if i in spine:
            floor = h.when
        elif not ((floor == datetime.min or h.when >= floor - ORDER_SLACK)
                  and (ceiling[i] == datetime.max or h.when <= ceiling[i] + ORDER_SLACK)):
            continue
        out.append(h)
    return out


def clean(text: str) -> str:
    """``text`` without the invisible marks and the control characters (a NUL included)."""
    return text.translate(_DROP).replace("\u00a0", " ").replace("\u202f", " ").strip()


def _sender(body: str) -> "tuple[str, str]":
    """``(name, text)`` of what follows a header; ``("", body)`` for a notice of the system, which
    has no name, and for a name no contact could have. A name its sender chose keeps its
    :data:`CHOSEN_MARK`, written one way: «~ Name»."""
    cut = body.find(": ")
    if cut < 0 and body.rstrip().endswith(":"):
        cut = len(body.rstrip()) - 1           # a message whose words start on the next line
    if cut < 0:
        return "", body
    written = clean(body[:cut])
    name = " ".join(written.removeprefix(CHOSEN_MARK).split())
    if not 0 < len(name) <= MAX_NAME_CHARS:
        return "", body
    mark = f"{CHOSEN_MARK} " if written.startswith(CHOSEN_MARK) else ""
    return mark + name, body[cut + 1:].removeprefix(" ")


def read_export(data: bytes, tz: tzinfo, *, date_order: str = "") -> Export:
    """Read one exported conversation. ``tz`` is the clock its times are on (the file does not say).
    ``date_order`` (``"dmy"`` / ``"mdy"``) is asked only of a file that does not settle it: what the
    file proves wins. Raises :class:`ExportRefused`."""
    rows = [row.removesuffix("\r") for row in _text_of(data).split("\n")]
    start = next((i for i, row in enumerate(rows) if clean(row)), len(rows))
    if start == len(rows) or _head(rows[start], start) is None:
        raise ExportRefused(NOT_AN_EXPORT)     # an export starts with a message, always
    shaped = [h for i, row in enumerate(rows) if (h := _head(row, i)) is not None]
    if len(shaped) > MAX_MESSAGES:
        raise ExportRefused(TOO_MANY_MESSAGES)
    order = _date_order(shaped, date_order)
    heads = _messages(shaped, order)

    lines: "list[ExportLine]" = []
    names: "dict[str, int]" = {}
    senders: "set[str]" = set()
    system = omitted = media = deleted = empty = 0
    at_second: "dict[datetime, int]" = {}
    stamps: "list[float]" = []
    known = {h.line for h in shaped}
    kept = {h.line for h in heads}
    cuts = [h.line for h in shaped if h.line in kept or _sender(rows[h.line][h.body:])[0]]
    ends = dict(zip(cuts, [*cuts[1:], len(rows)]))
    left_out = sum(1 for cut in cuts if cut not in kept
                   for i in range(cut, ends[cut]) if clean(rows[i]))
    odd = 0
    for n, h in enumerate(heads):
        end = ends[h.line]
        odd += sum(1 for i in range(h.line + 1, end)
                   if i not in known and _DATED.match(rows[i]) is not None)
        # Android has no seconds: the messages of one minute keep their order by a millisecond each
        k = at_second.get(h.when, 0)
        at_second[h.when] = k + 1
        at = h.when.replace(tzinfo=tz).timestamp() + min(k, 999) / 1000.0
        stamps.append(at)
        name, first = _sender(rows[h.line][h.body:])
        if not name:
            system += 1
            continue
        whole = "\n".join([first, *rows[h.line + 1:end]])
        words = _EDITED.sub("", clean(whole)).rstrip()
        if _DELETED.fullmatch(words):
            deleted += 1
            senders.add(name)
            continue
        caption = clean(_MEDIA.sub("", words, count=1))
        if caption != words:
            omitted += 1
            senders.add(name)
            if not caption:
                media += 1
                continue
        elif h.bracket and first.startswith("\u200e"):
            system += 1                        # an iPhone writes its notices under the group's name
            continue
        if not caption:
            empty += 1
            continue
        senders.add(name)
        names[name] = names.get(name, 0) + 1
        lines.append(ExportLine(n=n + 1, name=name, at=at, text=caption))
    return Export(lines=tuple(lines), names=tuple(names.items()), date_order=order,
                  first=min(stamps), last=max(stamps), messages=len(heads), system=system,
                  omitted=omitted, media=media, deleted=deleted, empty=empty,
                  senders=len(senders),
                  continuations=sum(1 for i in range(start, len(rows)) if clean(rows[i]))
                  - len(heads) - left_out, backdated=len(shaped) - len(heads),
                  left_out=left_out, unrecognised=odd)
