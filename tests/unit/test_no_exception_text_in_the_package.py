"""Package-wide: what is done with an exception is read from the source, handler by handler.

An exception's text is written by somebody else: the HTTP client, the provider, a parser. It may quote
the request, and the request carries a credential (``cogno_gateway.failure``). So the name an ``except``
binds may be used only in ways that yield no text of it: its type, an integer it carries, the helpers
that answer with the class and the status. Every other use is listed by this test, and so is anything
that prints the exception being handled without naming it (``logger.exception``, ``exc_info=``,
``traceback``). A function that takes an exception as an argument is held to the same rule, or a helper
would be the way around it.

The rule is on USES and not on log calls: ``why = str(exc)`` three lines above the log call is the same
defect, and a sentinel that looked only inside the call would pass it.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

import cogno_gateway

PKG = Path(cogno_gateway.__file__).parent

#: Calls that take the exception and give back no text of it. The first two are the language's; the
#: others are this package's own and are read by this same test.
SAFE_CALLS = {"type", "isinstance", "failure_status", "failure_detail", "without_text",
              "_own_words", "_provider_words", "_retry_wait", "_is_transport_error"}

#: Attributes that are a number, never a text.
SAFE_ATTRIBUTES = {"errno"}

#: Reviewed, one by one: (module, function, the use as written) → why no text gets out.
ALLOWED = {
    ("failure", "without_text", "vars(exc)"):
        "copies the attributes (request, response) onto the replacement; the text is in args",
    ("failure", "_own_words", "str(exc)"):
        "returned only when it is, end to end, the message this package writes itself",
    ("failure", "_provider_words", "str(exc)"):
        "Telegram only: failure_detail masks the token in it before anybody reads it",
    ("net", "_try_open", "(candidate.family, exc)"):
        "kept for `_exhausted`, which writes its class",
    ("net", "start_tls", "(self._candidates[index].family, exc)"):
        "kept for `_exhausted`, which writes its class",
}

_EXCEPTION_TYPE = re.compile(r"""["']?[\w.]*(?:Error|Exception)["']?""")
_LEVELS = {"debug", "info", "warning", "error", "critical", "log"}


def _bound_by(fn: "ast.FunctionDef | ast.AsyncFunctionDef") -> set[str]:
    """The parameters of ``fn`` that are an exception, by their annotation."""
    args = [*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs]
    return {a.arg for a in args
            if a.annotation is not None and _EXCEPTION_TYPE.fullmatch(ast.unparse(a.annotation))}


class _Reader(ast.NodeVisitor):
    def __init__(self, module: str) -> None:
        self.module = module
        self.functions: list[str] = []
        self.names: list[set[str]] = []
        self.parents: list[ast.AST] = []
        self.found: list[tuple[str, str, str]] = []
        self.handlers = 0

    def _add(self, node: ast.AST) -> None:
        where = self.functions[-1] if self.functions else "<module>"
        self.found.append((self.module, where, ast.unparse(node)))

    def visit(self, node: ast.AST) -> None:
        self.parents.append(node)
        super().visit(node)
        self.parents.pop()

    def _function(self, node: "ast.FunctionDef | ast.AsyncFunctionDef") -> None:
        self.functions.append(node.name)
        self.names.append(_bound_by(node))
        self.generic_visit(node)
        self.names.pop()
        self.functions.pop()

    visit_FunctionDef = visit_AsyncFunctionDef = _function      # type: ignore[assignment]

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        self.handlers += 1
        self.names.append({node.name} if node.name else set())
        self.generic_visit(node)
        self.names.pop()

    def visit_Name(self, node: ast.Name) -> None:
        if not (isinstance(node.ctx, ast.Load) and any(node.id in names for names in self.names)):
            return
        parent, outer = self.parents[-2], self.parents[-3]
        if isinstance(parent, ast.Call) and node in parent.args:
            called = parent.func
            name = called.id if isinstance(called, ast.Name) else ""
            if name in SAFE_CALLS:
                return
            # ``getattr(exc, "response", None)`` reads one attribute; what is done with it is the
            # helper's business, and only a helper of ``failure`` or ``retry`` may.
            if name == "getattr" and self.module in ("failure", "retry"):
                return
            self._add(parent)
        elif isinstance(parent, ast.Attribute):
            if parent.attr not in SAFE_ATTRIBUTES:
                self._add(outer if isinstance(outer, ast.Call) else parent)
        else:
            self._add(parent)

    def visit_Call(self, node: ast.Call) -> None:
        called = node.func
        if isinstance(called, ast.Attribute):
            if called.attr == "exception" and ast.unparse(called.value) in ("logger", "log", "logging"):
                self._add(node)
            if called.attr in _LEVELS | {"exception"} and any(
                    k.arg in ("exc_info", "stack_info") for k in node.keywords):
                self._add(node)
            if ast.unparse(called.value) == "traceback" or called.attr == "exc_info":
                self._add(node)
        self.generic_visit(node)


def _read(module: str, source: str) -> _Reader:
    reader = _Reader(module)
    reader.visit(ast.parse(source))
    return reader


def _package() -> list[_Reader]:
    return [_read(path.relative_to(PKG).with_suffix("").as_posix(), path.read_text(encoding="utf-8"))
            for path in sorted(PKG.rglob("*.py"))]


def test_no_handler_takes_the_text_of_its_exception():
    readers = _package()
    assert sum(r.handlers for r in readers) >= 50, "the reader is not reading the package"
    found = {use for r in readers for use in r.found}
    assert found - set(ALLOWED) == set(), "say the class and the status: cogno_gateway.failure"
    assert set(ALLOWED) - found == set(), "an allowed use the source no longer has"


PLANTED = {
    "a log argument": 'logger.warning("failed: %s", exc)',
    "str in a log argument": 'logger.warning("failed: %s", str(exc))',
    "repr in a log argument": 'logger.warning("failed: %s", repr(exc))',
    "an f-string": 'logger.warning(f"failed: {exc}")',
    "a percent": 'logger.warning("failed: %s" % exc)',
    "a format call": 'logger.warning("failed: {}".format(exc))',
    "the arguments": 'logger.warning("failed: %s", exc.args)',
    "the response body": 'logger.warning("failed: %s", exc.response.text)',
    "the request": 'logger.warning("failed: %s", exc.request.url)',
    "a variable first": 'why = str(exc)\n        logger.warning("failed: %s", why)',
    "a returned field": "return SendResult(ok=False, error=str(exc))",
    "a raised message": 'raise GatewayError(f"failed: {exc}") from None',
    "a raised argument": 'raise GatewayError("failed", exc) from None',
    "a kept cause": 'raise GatewayError("failed") from exc',
    "the traceback": 'logger.exception("failed")',
    "exc_info": 'logger.warning("failed", exc_info=True)',
    "the traceback module": "return traceback.format_exc()",
    "the current exception": "return sys.exc_info()",
}
_HANDLER = "async def f():\n    try:\n        await g()\n    except Exception as exc:\n        {}\n"


@pytest.mark.parametrize("shape", list(PLANTED))
def test_the_reader_sees_each_way_of_taking_the_text(shape):
    assert _read("planted", _HANDLER.format(PLANTED[shape])).found


@pytest.mark.parametrize("line", [
    'logger.warning("failed: %s", type(exc).__name__)',
    'logger.warning("failed: %s status=%s", type(exc).__name__, failure_status(exc))',
    "return SendResult(ok=False, error=failure_detail(exc))",
    "raise without_text(exc) from None",
    "return exc.errno == 2",
    "return None",
    "raise",
])
def test_the_reader_passes_the_class_and_the_status(line):
    assert _read("planted", _HANDLER.format(line)).found == []


def test_the_reader_follows_an_exception_into_a_helper():
    """The way around the rule: hand the exception to a function and take its text there."""
    helper = "def why(error: 'httpx.HTTPError') -> str:\n    return str(error)\n"
    assert _read("planted", helper).found == [("planted", "why", "str(error)")]
