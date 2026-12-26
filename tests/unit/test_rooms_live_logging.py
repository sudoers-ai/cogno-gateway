"""Every line ``rooms.live`` logs is in ``LOGGING.md``, at its level, and holds no text and no id."""

from __future__ import annotations

import ast
import logging
from pathlib import Path

import pytest

from cogno_gateway.rooms.live.modes import MODES
from cogno_gateway.rooms.live.turn import REASONS
from tests.unit.live_club import CHAT, QUESTION, Club

ROOT = Path(__file__).resolve().parents[2]
SECTION = "## `rooms.live`"
#: What a line may hold: a closed word or the name of a class.
FIELDS = {"mode", "reason", "stop", "op", "error"}


def _logged() -> "dict[str, tuple[str, frozenset[str]]]":
    """event → (level, fields), read from the calls themselves."""
    out: "dict[str, tuple[str, frozenset[str]]]" = {}
    for path in sorted((ROOT / "cogno_gateway" / "rooms" / "live").glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name) and node.func.value.id == "log"):
                continue
            message = node.args[0]
            assert isinstance(message, ast.Constant), f"{path.name}: a log message must be a literal"
            first, *rest = str(message.value).split()
            assert first.startswith("event=")
            seen = (node.func.attr.upper(), frozenset(part.split("=")[0] for part in rest))
            assert out.setdefault(first[len("event="):], seen) == seen
    return out


def _catalogued() -> "dict[str, tuple[str, frozenset[str]]]":
    text = (ROOT / "LOGGING.md").read_text(encoding="utf-8")
    assert text.count(SECTION) == 1
    rows = [line.split("|")[1:5] for line in text.split(SECTION)[1].split("\n## ")[0].splitlines()
            if line.startswith("| `")]
    return {event.strip().strip("`"): (level.strip(), frozenset(fields.replace("`", "").split()) - {"—"})
            for event, level, fields, _when in rows}


def test_the_catalogue_and_the_code_say_the_same():
    assert _logged() == _catalogued() and len(_logged()) == 5
    assert all(level in {"INFO", "WARNING"} and fields <= FIELDS for level, fields in _logged().values())


def _fields(record: logging.LogRecord) -> "dict[str, str]":
    return dict(part.split("=", 1) for part in record.getMessage().split())


@pytest.mark.parametrize("stop, text, line", [
    ("done", QUESTION, {"event": "group_engage_spoke", "mode": "question"}),
    ("blocked", QUESTION, {"event": "group_engage_silent", "reason": "turn_not_sayable", "stop": "blocked"}),
    ("Zuleica disse não", QUESTION, {"event": "group_engage_silent", "reason": "turn_not_sayable", "stop": "other"}),
    ("done", CHAT, {"event": "group_engage_silent", "reason": "no_mode", "stop": "none"})])
async def test_a_turn_says_once_what_became_of_it(stop, text, line, caplog):
    club = Club()
    club.reply.stop_reason = stop
    with caplog.at_level(logging.DEBUG):
        await club.speak(text)
    assert [_fields(r) for r in caplog.records] == [line]
    assert line.get("mode", "question") in MODES and line.get("reason", "off") in REASONS


async def test_a_switch_that_is_off_and_a_message_that_is_not_text_write_no_line(caplog):
    club = Club()
    with caplog.at_level(logging.DEBUG):
        assert (await club.speak(QUESTION, enabled=False)).reason == "off"
        assert (await club.speak("")).reason == "not_text"
        club.group = club.row(chatty=False)
        assert (await club.speak(QUESTION)).reason == "off"
    assert caplog.records == []


async def test_what_people_wrote_and_who_they_are_reach_no_line(caplog):
    """Every way in at once, broken at every command of the store, and whatever was logged is read back."""
    private = ["Zuleica", "Prado", "Norberto", "Quina", "777", "club", "FOLHA", "portão", "faleceu", "segredo",
               "in1", "out1"]
    with caplog.at_level(logging.DEBUG):
        for step in range(16):
            club = Club()
            club.redis.breaks_after = step
            club.reply.reply = "Às sete, segredo."
            await club.hear("robô, chega, minha avó faleceu", "12", team=step % 2 == 0)
            for text in (QUESTION, "Zuleica, abre o portão?"):
                await club.speak(text)
    assert len(caplog.records) > 40
    for record in caplog.records:
        assert set(_fields(record)) <= FIELDS | {"event"}
        assert not [word for word in private if word in record.getMessage()]
        assert record.exc_info is None
