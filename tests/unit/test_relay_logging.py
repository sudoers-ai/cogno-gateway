"""Every event of ``cogno_gateway.relay`` is in ``LOGGING.md``, and its lines carry no text of others."""

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MODULES = sorted((ROOT / "cogno_gateway" / "relay").glob("*.py"))
#: The name of one line, as it is written in the code and in the document.
EVENT = re.compile(r"event=([a-z_]+)")


def log_calls(path):
    """``(format, arguments)`` of every call of the module's logger."""
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "logger"):
            yield node.args[0], node.args[1:], node.keywords


def test_every_event_is_in_the_document_and_every_documented_one_exists():
    written = {EVENT.search(form.value).group(1) for path in MODULES for form, _, _ in log_calls(path)}
    document = (ROOT / "LOGGING.md").read_text(encoding="utf-8")
    section = document.split("### `cogno_gateway.relay`", 1)[1].split("\n## ", 1)[0].split("\n### ", 1)[0]
    assert len(written) == 16
    assert set(EVENT.findall(section)) == written


@pytest.mark.parametrize("path", MODULES, ids=lambda p: p.stem)
def test_an_identifier_goes_by_its_digest_and_an_error_by_its_class(path):
    for form, args, keywords in log_calls(path):
        assert isinstance(form, ast.Constant) and not keywords           # no f-string, no traceback
        fields = re.findall(r"([a-z_]+)=%", form.value)
        assert len(fields) == len(args)
        assert not {"tenant", "tenant_id", "user_id", "to_id", "text", "name", "room"} & set(fields)
        for name, value in zip(fields, args):
            said = ast.unparse(value)
            if name.endswith("_sha"):
                assert "digest_of(" in said or "_sha(" in said
            if name == "error":
                assert said == "error" or "type(exc).__name__" in said
