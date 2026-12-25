"""Every line the ``rooms`` package logs is in ``LOGGING.md``, at its level, and holds no text or id."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SECTION = "## `rooms`"
#: What a line may hold: a count, a closed word or the name of a class.
FIELDS = {"op", "error", "book", "waited_ms", "count"}


def _logged() -> "dict[str, tuple[str, frozenset[str]]]":
    """event → (level, fields), read from the calls themselves."""
    out: "dict[str, tuple[str, frozenset[str]]]" = {}
    for path in sorted((ROOT / "cogno_gateway" / "rooms").glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name) and node.func.value.id == "log"):
                continue
            message = node.args[0]
            assert isinstance(message, ast.Constant), f"{path.name}: a log message must be a literal"
            first, *rest = str(message.value).split()
            assert first.startswith("event=")
            fields = frozenset(part.split("=")[0] for part in rest)
            seen = out.setdefault(first[len("event="):], (node.func.attr.upper(), fields))
            assert seen == (node.func.attr.upper(), fields)
    return out


def _catalogued() -> "dict[str, tuple[str, frozenset[str]]]":
    text = (ROOT / "LOGGING.md").read_text(encoding="utf-8")
    assert text.count(SECTION) == 1
    rows = [line.split("|")[1:5] for line in text.split(SECTION)[1].split("\n## ")[0].splitlines()
            if line.startswith("| `")]
    return {event.strip().strip("`"): (level.strip(), frozenset(fields.replace("`", "").split()) - {"—"})
            for event, level, fields, _when in rows}


def test_the_catalogue_and_the_code_say_the_same():
    assert _logged() == _catalogued() and len(_logged()) == 10


def test_no_line_holds_a_text_or_an_id():
    for event, (level, fields) in _logged().items():
        assert level in {"INFO", "WARNING"} and fields <= FIELDS, event
