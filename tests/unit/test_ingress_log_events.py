"""Every log event of ``cogno_gateway.ingress`` is in ``LOGGING.md``, and no line has room for a secret."""

import ast
import re
from pathlib import Path

import cogno_gateway.ingress

PACKAGE = Path(cogno_gateway.ingress.__file__).parent
CATALOGUE = (Path(__file__).parents[2] / "LOGGING.md").read_text(encoding="utf-8")
#: The only fields a line of this package may have.
FIELDS = {"event", "session_sha", "buffered", "tenant_sha", "family", "candidates", "provider", "error",
          "batched", "key_sha", "claims", "channel", "chars"}


def _formats():
    """The format of every logger call in the package, with its adjacent literals joined."""
    for path in sorted(PACKAGE.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name) and node.func.value.id == "logger"):
                yield node.func.attr, ast.literal_eval(node.args[0])


def test_every_event_is_in_the_catalogue():
    events = {re.match(r"event=(\w+)", text).group(1) for _, text in _formats()}
    assert len(events) == 12
    assert {e for e in events if f"`event={e}`" not in CATALOGUE} == set()


def test_no_line_has_a_field_for_a_secret_or_an_id():
    for _, text in _formats():
        assert set(re.findall(r"(\w+)=", text)) <= FIELDS, text


def test_one_line_per_accepted_message_is_the_only_info():
    assert [text.split()[0] for level, text in _formats() if level != "warning"] == ["event=inbound_accepted"]
