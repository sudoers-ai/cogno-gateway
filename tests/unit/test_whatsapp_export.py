"""The reader of an exported WhatsApp conversation (`cogno_gateway.whatsapp_export`).

Every name and every word is invented; the words are Portuguese because the notices of a Portuguese
export are part of what is read. ONE shape was checked against a file the app wrote (its header and
its line structure): Android in English, `M/D/YY`, 24 hours, no seconds, « - ». Every other shape
here is marked «shape not checked on a real file»: it is what the app is known to write.
"""

from __future__ import annotations

import io
import time
import zipfile
from datetime import datetime, timedelta, timezone

import pytest

from cogno_gateway import whatsapp_export as we

TZ = timezone(timedelta(hours=-3))
NOT_CHECKED = "shape not checked on a real file"


def read(text, **kw):
    return we.read_export(text.encode("utf-8"), TZ, **kw)


def zipped(*entries, method=zipfile.ZIP_DEFLATED):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", method) as z:
        for name, body in entries:
            z.writestr(name, body)
    return out.getvalue()


def refused(data, **kw):
    with pytest.raises(we.ExportRefused) as caught:
        we.read_export(data, TZ, **kw)
    return caught.value.code


def when(line):
    return datetime.fromtimestamp(line.at, TZ).strftime("%Y-%m-%d %H:%M:%S")


# ── Android in English: a zip with a `.txt` and a contact card ───────────────────────────────────

def _android_english():
    """A long invented conversation: notices without «: », omitted files and messages of several
    lines, with one- and two-digit months and days."""
    names = ["Bia Nuvem", "Caio", "Tia Chuva ♣"]
    at = datetime(2030, 11, 28, 7, 5)
    rows, want = [], {"system": 0, "omitted": 0, "continuations": 0, "messages": 0}
    for i in range(300):
        head = f"{at.month}/{at.day}/{at:%y}, {at:%H:%M} - "
        want["messages"] += 1
        if i % 80 == 0:
            rows.append(head + "Bia Nuvem added Caio")
            want["system"] += 1
        elif i % 13 == 0:
            rows.append(head + f"{names[i % 3]}: <Media omitted>")
            want["omitted"] += 1
        else:
            rows.append(head + f"{names[i % 3]}: recado {i}: às 10:30 - ok")
            if i % 4 == 0:
                rows += ["segunda linha", "", "- quarta linha"]
                want["continuations"] += 2                      # the blank one is not counted
        at += timedelta(hours=11, minutes=53)
    return "\n".join(rows) + "\n", want


def test_a_whole_conversation_is_read_from_the_zip():
    text, want = _android_english()
    got = we.read_export(zipped(("WhatsApp Chat with Turma Fictícia♣.txt", text),
                                ("Contato Inventado.vcf", "BEGIN:VCARD")), TZ)
    assert got.date_order == "mdy"
    assert {k: getattr(got, k) for k in want} == want
    assert got.media == want["omitted"] and got.deleted == got.empty == 0
    assert got.senders == len(got.names) == 3
    assert got.backdated == got.unrecognised == 0
    assert got.messages == len(got.lines) + got.system + got.media
    first = got.lines[0]
    assert (when(first), first.name, first.text) == (
        "2030-11-28 18:58:00", "Caio", "recado 1: às 10:30 - ok")
    several = next(x for x in got.lines if "\n" in x.text)
    assert several.text.split("\n")[1:] == ["segunda linha", "", "- quarta linha"]


@pytest.mark.parametrize("head", ["1/2/31, 09:05 - ", "1/12/31, 09:05 - ", "11/2/31, 09:05 - ",
                                  "11/12/31, 09:05 - "])
def test_the_four_widths_of_a_header(head):
    got = read(f"{head}Caio: oi\n12/25/31, 10:00 - Caio: tchau\n12/26/31, 10:00 - Caio: até\n")
    assert [x.text for x in got.lines] == ["oi", "tchau", "até"]
    assert when(got.lines[0])[5:] == (
        f"{int(head.split('/')[0]):02d}-{int(head.split('/')[1]):02d} 09:05:00")


# ── the other shapes ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text, at", [
    pytest.param("24/12/2031 09:15 - Ana Sol: bom dia", "2031-12-24 09:15:00",
                 id=f"Android pt-BR: {NOT_CHECKED}"),
    pytest.param("12/24/31, 9:15\u202fPM - Ana Sol: bom dia", "2031-12-24 21:15:00",
                 id=f"Android en with AM/PM: {NOT_CHECKED}"),
    pytest.param("12/24/31, 12:15 AM - Ana Sol: bom dia", "2031-12-24 00:15:00",
                 id=f"midnight in AM/PM: {NOT_CHECKED}"),
    pytest.param("[24/12/2031, 09:15:32] Ana Sol: bom dia", "2031-12-24 09:15:32",
                 id=f"iPhone pt-BR: {NOT_CHECKED}"),
    pytest.param("\u200e[12/24/31, 9:15:32\u202fPM] ~\u202fAna Sol: \u200ebom dia"
                 .replace(": \u200e", ": "), "2031-12-24 21:15:32",
                 id=f"iPhone en, invisible mark first: {NOT_CHECKED}"),
    pytest.param("\ufeff24/12/2031 09:15 - Ana Sol: bom dia\r", "2031-12-24 09:15:00",
                 id=f"BOM and CRLF: {NOT_CHECKED}"),
])
def test_the_other_shapes(text, at):
    got = read(text + "\n")
    name = "~ Ana Sol" if "~" in text else "Ana Sol"      # the mark of a name the sender chose stays
    assert [(when(x), x.name, x.text) for x in got.lines] == [(at, name, "bom dia")]


@pytest.mark.parametrize("body, kept, field", [
    ("<Mídia oculta>", None, "media"),
    ("\u200eimagem ocultada", None, "media"),
    ("\u200eimage omitted", None, "media"),
    ("\u200e<attached: 0001-PHOTO.jpg>", None, "media"),
    ("IMG-0001.jpg (arquivo anexado)\nolha o bolo", "olha o bolo", "omitted"),
    ("olha o bolo \u200e<anexado: 0001-PHOTO.jpg>", "olha o bolo", "omitted"),
    ("Mensagem apagada", None, "deleted"),
    ("\u200eThis message was deleted.", None, "deleted"),
    ("chego às 9 \u200e<Mensagem editada>", "chego às 9", None),
    ("oi\x00 gente\u200e", "oi gente", None),
    ("null e <coisas> assim", "null e <coisas> assim", None),
])
def test_what_is_not_words_stays_out_and_the_caption_stays(body, kept, field):
    """Shape not checked on a real file, but for the omitted file in English."""
    got = read(f"[24/12/2031, 09:15:32] Ana Sol: {body}\n[24/12/2031, 09:16:00] Ana Sol: fim\n")
    assert [x.text for x in got.lines] == ([kept] if kept else []) + ["fim"]
    if field:
        assert getattr(got, field) == 1
    assert got.messages == 2 == len(got.lines) + got.system + got.media + got.deleted + got.empty


def test_an_iphone_notice_under_the_groups_name_is_not_a_person():
    got = read("[24/12/2031, 09:15:32] Turma: \u200eMessages are end-to-end encrypted.\n"
               "[24/12/2031, 09:16:00] Ana Sol: oi\n")
    assert got.names == (("Ana Sol", 1),) and got.system == 1 == got.senders


# ── day and month: the whole file, never a line ──────────────────────────────────────────────────

def test_the_days_over_twelve_settle_every_line_before_them():
    got = read("5/6/31, 09:00 - Caio: a\n5/7/31, 09:00 - Caio: b\n5/13/31, 09:00 - Caio: c\n"
               "5/14/31, 09:00 - Caio: d\n")
    assert got.date_order == "mdy"
    assert [when(x)[:10] for x in got.lines] == ["2031-05-06", "2031-05-07", "2031-05-13",
                                                 "2031-05-14"]
    got = read("5/6/31, 09:00 - Caio: a\n13/6/31, 09:00 - Caio: c\n14/6/31, 09:00 - Caio: d\n")
    assert [when(x)[:10] for x in got.lines] == ["2031-06-05", "2031-06-13", "2031-06-14"]


def test_the_rising_dates_settle_it_when_no_day_is_over_twelve():
    rows = "".join(f"{day}/31, 09:00 - Caio: a\n" for day in ("5/1", "5/9", "6/2", "6/10", "7/3"))
    assert read(rows).date_order == "mdy"


def test_a_file_that_settles_nothing_is_refused_and_takes_the_answer():
    text = "5/6/31, 09:00 - Caio: a\n5/7/31, 09:00 - Caio: b\n"
    assert refused(text.encode()) == "date_order_unknown"
    assert when(read(text, date_order="dmy").lines[1])[:10] == "2031-07-05"
    assert when(read(text, date_order="mdy").lines[1])[:10] == "2031-05-07"
    assert refused(text.encode(), date_order="ymd") == "date_order_unknown"


def test_what_the_file_proves_wins_over_the_answer():
    assert read("5/13/31, 09:00 - Caio: a\n", date_order="dmy").date_order == "mdy"


def test_a_pasted_date_in_the_other_order_does_not_outvote_the_file():
    rows = [f"5/{d}/31, 09:{m:02d} - Caio: x" for d in range(13, 29) for m in range(10)]
    rows.insert(80, "25/3/31, 09:00 - Outra Pessoa: colado")
    got = read("\n".join(rows))
    assert got.date_order == "mdy" and [n for n, _ in got.names] == ["Caio"]


OWN = ["01/12/2031 09:00 - Ana: oi", "02/12/2031 09:00 - Ana: olha", "03/12/2031 09:00 - Bia: ok"]


@pytest.mark.parametrize("rows", [
    [*OWN[:2], "12/25/31, 09:00 - Outra Pessoa: colado", OWN[2]],
    [*OWN, "12/25/31, 09:00 - Outra Pessoa: colado"],
    [*OWN, "05/01/2031 10:00 - Outra Pessoa: antigo"]])
def test_one_pasted_header_never_decides_the_order_of_the_file(rows):
    text = "\n".join(rows)
    assert refused(text.encode()) == "date_order_unknown"
    got = read(text, date_order="dmy")
    assert [(when(x)[:10], x.name) for x in got.lines] == [
        ("2031-12-01", "Ana"), ("2031-12-02", "Ana"), ("2031-12-03", "Bia")]


def test_a_stretch_pasted_in_the_other_order_does_not_outvote_a_short_file():
    rows = [f"{day}/12/2031 09:00 - Ana: oi" for day in range(10, 20)]
    rows[5:5] = [f"11/{day}/31, 09:00 - Outra Pessoa: colado" for day in (20, 21, 22)]
    got = read("\n".join(rows))
    assert got.date_order == "dmy" and got.names == (("Ana", 10),) and got.backdated == 3


# ── a header inside a message ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("pasted", ["12/20/31, 08:00 - Vera: eu pago tudo",
                                    "12/20/35, 08:00 - Vera: eu pago tudo"])
def test_a_line_of_somebody_else_out_of_order_enters_nobodys_words(pasted):
    got = read(f"12/24/31, 09:00 - Caio: olha isso\n{pasted}\n"
               "12/24/31, 09:20 - Caio: viu?\n12/25/31, 09:00 - Bia: vi\n")
    assert [n for n, _ in got.names] == ["Caio", "Bia"]
    assert got.lines[0].text == "olha isso"
    assert got.backdated == 1 and got.messages == 3 and got.left_out == 1


@pytest.mark.parametrize("before, kept", (("vou de carro", ["vou de carro", "ok"]),
                                          ("<Media omitted>", ["ok"]),
                                          ("This message was deleted", ["ok"])))
def test_a_late_message_of_one_person_is_never_the_text_of_another(before, kept):
    got = read(f"12/24/31, 14:00 - Ana Nuvem: {before}\n12/24/31, 10:00 - Beto Nuvem: estou doente\n"
               "me ligue\n12/24/31, 14:05 - Ana Nuvem: ok\n")
    assert [(x.name, x.text) for x in got.lines] == [("Ana Nuvem", k) for k in kept]
    assert (got.backdated, got.left_out, got.continuations) == (1, 2, 0)


def test_CONTRACT_a_header_that_fits_the_order_is_a_message_under_the_name_it_gives():
    """Nothing in a line says who typed it, so the reader answers with what the file says. A host
    that takes a name in here for proof of who wrote is using the wrong evidence."""
    got = read("12/24/31, 09:00 - Caio: olha\n12/24/31, 09:05 - Vera: combinado\n"
               "12/24/31, 09:10 - Caio: viu?\n12/25/31, 09:00 - Bia: vi\n")
    assert [(x.name, x.text) for x in got.lines] == [
        ("Caio", "olha"), ("Vera", "combinado"), ("Caio", "viu?"), ("Bia", "vi")]
    assert (got.backdated, got.left_out) == (0, 0)


def test_CONTRACT_the_longest_run_in_time_stays_and_the_rest_is_COUNTED():
    """The order of time is the only evidence there is: of two stretches that disagree, the longer
    one stays, and the file cannot say which was the real one. What the reader owes is the count,
    so the host can see that something was left out."""
    ahead = "".join(f"12/{day}/33, 09:00 - Vera: recado {day}\n" for day in (20, 21, 22))
    got = read("12/24/31, 09:00 - Caio: a\n12/25/31, 09:00 - Bia: b\n" + ahead
               + "12/26/31, 09:00 - Caio: c\n12/27/31, 09:00 - Bia: d\n")
    assert [x.name for x in got.lines] == ["Caio", "Bia", "Vera", "Vera", "Vera"]
    assert (got.messages, got.backdated, got.left_out) == (5, 2, 2)


def test_a_dated_line_with_no_sender_is_still_text():
    got = read("12/24/31, 14:00 - Ana Nuvem: agenda\n12/20/31, 10:00 - reunião geral\n"
               "12/24/31, 14:05 - Ana Nuvem: ok\n")
    assert got.lines[0].text == "agenda\n12/20/31, 10:00 - reunião geral"
    assert (got.backdated, got.left_out, got.continuations) == (1, 0, 1)


def test_a_year_no_conversation_has_is_not_a_message():
    got = read("24/12/2031 09:00 - Caio: oi\n31/12/9999 21:00 - Bia: colado\nresto\n")
    assert [(x.name, x.text) for x in got.lines] == [("Caio", "oi")]
    assert (when(got.lines[0])[:10], got.backdated, got.left_out) == ("2031-12-24", 1, 2)


def test_a_message_a_few_minutes_late_is_still_a_message():
    got = read("12/24/31, 09:10 - Caio: a\n12/24/31, 09:04 - Bia: b\n12/24/31, 09:12 - Caio: c\n")
    assert [x.name for x in got.lines] == ["Caio", "Bia", "Caio"]


def test_the_messages_of_one_minute_keep_their_order():
    got = read("".join(f"12/24/31, 09:10 - Caio: {i}\n" for i in range(5)))
    ats = [x.at for x in got.lines]
    assert ats == sorted(set(ats)) and ats[-1] - ats[0] < 1


# ── the container is untrusted ───────────────────────────────────────────────────────────────────

GOOD = "12/24/31, 09:10 - Caio: oi\n"


@pytest.mark.parametrize("name", ["../fora.txt", "/etc/fora.txt", "a/../../fora.txt",
                                  "..\\fora.txt", "C:\\fora.txt", "__MACOSX/._chat.txt"])
def test_a_name_that_climbs_out_is_never_a_candidate(name, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert refused(zipped((name, GOOD))) == "bad_zip"
    assert len(we.read_export(zipped((name, "x"), ("chat.txt", GOOD)), TZ).lines) == 1
    assert list(tmp_path.iterdir()) == []


def test_a_zip_with_no_conversation_or_two_is_refused():
    assert refused(zipped(("foto.jpg", "x"))) == "bad_zip"
    assert refused(zipped(("a.txt", GOOD), ("b.txt", GOOD))) == "bad_zip"
    assert len(we.read_export(zipped(("_chat.txt", GOOD), ("notas.txt", "x")), TZ).lines) == 1


def test_a_bomb_is_stopped_whatever_size_it_declares(monkeypatch):
    bomb = zipped(("chat.txt", GOOD + "a" * (3 * 1024 * 1024)))
    assert len(bomb) < 20_000 and refused(bomb) == "bad_zip"
    monkeypatch.setattr(we, "MAX_TEXT_BYTES", 1000)
    assert refused(zipped(("chat.txt", GOOD + "a" * 5000))) == "too_many_messages"


def test_the_ceilings(monkeypatch):
    monkeypatch.setattr(we, "MAX_ZIP_ENTRIES", 3)
    assert refused(zipped(("chat.txt", GOOD), *((f"{i}.jpg", "x") for i in range(3)))) == "bad_zip"
    monkeypatch.setattr(we, "MAX_MESSAGES", 2)
    assert refused((GOOD * 3).encode()) == "too_many_messages"
    monkeypatch.setattr(we, "MAX_FILE_BYTES", 10)
    assert refused(GOOD.encode()) == "file_too_large"


def test_a_broken_locked_or_exotic_zip_is_refused():
    good = zipped(("chat.txt", GOOD * 50))
    assert refused(good[:60]) == "bad_zip"
    assert refused(zipped(("chat.txt", GOOD * 50), method=zipfile.ZIP_LZMA)) == "bad_zip"
    locked = bytearray(good)
    locked[good.index(b"PK\x01\x02") + 8] |= 1
    assert refused(bytes(locked)) == "bad_zip"


@pytest.mark.parametrize("data", [b"", b"\n\n", b"oi, tudo bem?\n", b"\xff\xfe1\x002\x00",
                                  "Lista\n12/24/31, 09:10 - Caio: oi".encode()])
def test_what_is_not_an_export(data):
    assert refused(data) == "not_an_export"


# ── nothing of the file leaks ────────────────────────────────────────────────────────────────────

def test_no_repr_and_no_refusal_carries_a_word_or_a_name():
    got = read(GOOD)
    assert "oi" not in repr(got.lines[0]) and "Caio" not in repr(got) + repr(got.lines)
    assert str(we.ExportRefused("bad_zip")) == "bad_zip"


def test_a_hostile_file_does_not_hold_the_reader():
    began = time.monotonic()
    read(GOOD + " " * 3_000_000 + "\n" + "<" * 500_000 + "\n" + "1/" * 500_000)
    read("".join(f"12/{1 + i % 28}/31, 09:10 - Caio: x\n" for i in range(20_000)))
    assert time.monotonic() - began < 5
