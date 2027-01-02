"""Package-wide: what is done with an exception, and with an answer, is read from the source.

An exception's text is written by somebody else: the HTTP client, the provider, a parser. It may quote
the request, and the request carries a credential (``cogno_gateway.failure``). So the name an ``except``
binds may be used only in ways that yield no text of it: its type, an integer it carries, the helpers
that answer with the class and the status. Every other use is listed by this test, and so are:

* whatever prints the exception being handled without naming it (``.exception(…)`` on anything,
  ``exc_info=``, ``sys.exc_info``, the ``traceback`` module under any name);
* every ``raise`` INSIDE a handler, bare, chained or ``from None``: what is raised there keeps the original
  exception as its ``__context__``. A replacement is raised once the handler has ended;
* the BODY of an answer, or what its request was made of, in a log call, in a raised message or in a
  returned reason, however many names it went through: whoever answers may repeat the request. The caller who
  asked may be given the provider's words with the credential masked. A log call may not.

A function that takes an exception as an argument is held to the same rule, or a helper would be the way
around it.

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
              "_own_words", "_provider_words", "_not_made", "_retry_wait", "_is_transport_error"}

#: Attributes that are a number, never a text.
SAFE_ATTRIBUTES = {"errno"}

#: What an answer, or the request behind it, is read through.
ANSWER = {"text", "content", "json", "read", "aread", "iter_text", "iter_lines", "iter_bytes",
          "reason_phrase", "headers", "request", "url"}

#: Calls that take a text and give back none of it that could be a credential.
CLEAN_CALLS = {"len", "bool", "int", "float", "isinstance", "type", "redact_token", "key_sha"}

#: Calls that give back what a provider said, with the credential masked: for whoever asked, never for a line.
WORDS = {"redact_token", "failure_detail", "_outcome"}

#: Reviewed, one by one: (module, function, the use as written) → why nothing of the request gets out.
ALLOWED = {
    ("failure", "without_text", "vars(exc)"):
        "copies the attributes (request, response) onto the replacement; the text is in args",
    ("failure", "_own_words", "str(exc)"):
        "returned only for a CredentialError, whose text is a constant, or when it is, end to end, the "
        "address-family walk this package writes",
    ("failure", "_provider_words", "str(exc)"):
        "read by failure_detail alone, and only with a token: redact_token masks it by value and by place",
    ("net", "_try_open", "(candidate.family, exc)"):
        "kept for `_exhausted`, which writes its class",
    ("net", "start_tls", "(self._candidates[index].family, exc)"):
        "kept for `_exhausted`, which writes its class",
    ("retry", "post_with_retry", "raise"):
        "ends in the `except CALL_ERRORS` of the send that called it, which returns a SendResult and "
        "raises nothing; what it quotes is an address with no key in it",
    ("telegram", "_post", "raise"):
        "ends in the `except CALL_ERRORS` of `send` and `_send_poll`, which return a SendResult and raise "
        "nothing",
    ("outbound_address", "_is_this_machine", "raise"):
        "a local bind that failed, before any request: it holds an errno, and `_verdict` swallows it",
    ("rooms/live/turn", "speak", "quiet.outcome"):
        "raised by this module alone, with a reason of the closed set `REASONS`, which `Outcome` checks when "
        "it is made; it takes no text",
    ("whatsapp_export", "_text_of", "raise ExportRefused … from None"):
        "a file somebody uploaded: no request is made in this module, and no credential reaches it",
    ("whatsapp_export", "_text_of_zip", "raise ExportRefused … from None"):
        "the same file, before it is a text",
}

_EXCEPTION_TYPE = re.compile(r"""["']?[\w.]*(?:Error|Exception)["']?""")
_LEVELS = {"debug", "info", "warning", "error", "critical", "log"}
_GROWS = {"append", "extend", "insert", "add", "update"}
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _bound_by(fn: "ast.FunctionDef | ast.AsyncFunctionDef") -> set[str]:
    """The parameters of ``fn`` that are an exception, by their annotation."""
    args = [*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs]
    return {a.arg for a in args
            if a.annotation is not None and _EXCEPTION_TYPE.fullmatch(ast.unparse(a.annotation))}


def _named(called: ast.expr) -> str:
    """The last name of what is called: ``warning`` of ``self._log.warning``."""
    return called.attr if isinstance(called, ast.Attribute) else getattr(called, "id", "")


class _Answer:
    """The names of one function that hold something of an answer, followed through its assignments."""

    def __init__(self, fn: ast.AST, *, in_a_line: bool = False) -> None:
        self.names: set[str] = set()
        self._in_a_line = in_a_line
        known = -1
        while known != len(self.names):
            known = len(self.names)
            for node in ast.walk(fn):
                self._spread(node)

    def _spread(self, node: ast.AST) -> None:
        if isinstance(node, ast.Assign):
            self._take(node.targets, node.value)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr)) and node.value is not None:
            self._take([node.target], node.value)
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
            self._take([node.target], node.iter)
        elif isinstance(node, ast.Call) and _named(node.func) in _GROWS \
                and isinstance(node.func, ast.Attribute):
            for arg in node.args:
                self._take([node.func.value], arg)

    def _take(self, targets: "list[ast.expr]", value: ast.expr) -> None:
        if self.holds(value):
            self.names |= {n.id for target in targets for n in ast.walk(target)
                           if isinstance(n, ast.Name) and n.id != "self"}

    def holds(self, node: ast.AST) -> bool:
        if isinstance(node, ast.Compare) or isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return False
        if isinstance(node, ast.Call) and _named(node.func) in WORDS | CLEAN_CALLS:
            return self._in_a_line and _named(node.func) in WORDS
        if isinstance(node, ast.IfExp):
            return self.holds(node.body) or self.holds(node.orelse)
        if isinstance(node, ast.Name):
            return node.id in self.names
        if isinstance(node, ast.Attribute) and node.attr in ANSWER:
            return True
        return any(self.holds(child) for child in ast.iter_child_nodes(node))


def _answers_out(fn: "ast.FunctionDef | ast.AsyncFunctionDef") -> list[str]:
    """Where ``fn`` writes an answer: a log call, a raise, a reason it returns."""
    answer, line, found = _Answer(fn), _Answer(fn, in_a_line=True), []
    reasons = fn.returns is not None and "tuple[bool, str]" in ast.unparse(fn.returns)
    for node in ast.walk(fn):
        written: list[ast.expr] = []
        if isinstance(node, ast.Call):
            if _named(node.func) in _LEVELS and isinstance(node.func, ast.Attribute) \
                    and "log" in _named(node.func.value).lower():
                found += [f"an answer in: {ast.unparse(w)}"
                          for w in (*node.args, *(k.value for k in node.keywords)) if line.holds(w)]
            else:
                written = [k.value for k in node.keywords if k.arg == "error"]
        elif isinstance(node, ast.Raise) and node.exc is not None:
            written = [node.exc]
        elif isinstance(node, ast.Return) and node.value is not None and reasons:
            written = [node.value]
        found += [f"an answer in: {ast.unparse(w)}" for w in written if answer.holds(w)]
    return found


class _Reader(ast.NodeVisitor):
    def __init__(self, module: str) -> None:
        self.module = module
        self.functions: list[str] = []
        self.names: list[set[str]] = []
        self.parents: list[ast.AST] = []
        self.found: list[tuple[str, str, str]] = []
        self.handlers = 0
        self.inside = 0             # how many handlers the statement being read is in

    def _add(self, use: "ast.AST | str") -> None:
        where = self.functions[-1] if self.functions else "<module>"
        self.found.append((self.module, where, use if isinstance(use, str) else ast.unparse(use)))

    def visit(self, node: ast.AST) -> None:
        self.parents.append(node)
        super().visit(node)
        self.parents.pop()

    def _function(self, node: "ast.FunctionDef | ast.AsyncFunctionDef") -> None:
        outermost = not any(isinstance(p, _FUNCTIONS) for p in self.parents[:-1])
        self.functions.append(node.name)
        self.names.append(_bound_by(node))
        for use in _answers_out(node) if outermost else ():
            self._add(use)
        self.generic_visit(node)
        self.names.pop()
        self.functions.pop()

    visit_FunctionDef = visit_AsyncFunctionDef = _function      # type: ignore[assignment]

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        self.handlers += 1
        self.inside += 1
        self.names.append({node.name} if node.name else set())
        self.generic_visit(node)
        self.names.pop()
        self.inside -= 1

    def visit_Raise(self, node: ast.Raise) -> None:
        if self.inside:
            cause = "" if node.exc is None or node.cause is None else f" … from {ast.unparse(node.cause)}"
            what = "" if node.exc is None else f" {_named(node.exc.func)}" if isinstance(
                node.exc, ast.Call) else f" {ast.unparse(node.exc)}"
            self._add(f"raise{what}{cause}")
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if not (isinstance(node.ctx, ast.Load) and any(node.id in names for names in self.names)):
            return
        parent, outer = self.parents[-2], self.parents[-3]
        if isinstance(parent, ast.Raise):
            return                      # listed by the raise itself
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

    def visit_Import(self, node: ast.Import) -> None:
        if any(a.name.split(".")[0] == "traceback" for a in node.names):
            self._add(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module == "traceback" or node.module == "sys" and any(
                a.name in ("exc_info", "exception") for a in node.names):
            self._add(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr == "exc_info" or ast.unparse(node) in ("sys.exception", "sys.last_value"):
            self._add(node)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        called = node.func
        if isinstance(called, ast.Attribute) and (
                called.attr == "exception" or ast.unparse(called.value) == "traceback"):
            self._add(node)
        elif any(k.arg in ("exc_info", "stack_info") for k in node.keywords):
            self._add(node)
        self.generic_visit(node)


def _read(module: str, source: str) -> _Reader:
    reader = _Reader(module)
    reader.visit(ast.parse(source))
    return reader


def _package() -> list[_Reader]:
    return [_read(path.relative_to(PKG).with_suffix("").as_posix(), path.read_text(encoding="utf-8"))
            for path in sorted(PKG.rglob("*.py"))]


def test_no_handler_takes_the_text_of_its_exception_and_no_line_repeats_an_answer():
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
    "a returned field": "return SendResult(error=str(exc))",
    "a raised message": 'raise GatewayError(f"failed: {exc}") from None',
    "a raised argument": 'raise GatewayError("failed", exc) from None',
    "a kept cause": 'raise GatewayError("failed") from exc',
    "a cause that is only hidden": 'raise GatewayError("failed") from None',
    "a cause nobody cut": 'raise GatewayError("failed")',
    "a clean replacement raised too soon": "raise without_text(exc) from None",
    "the exception itself, again": "raise",
    "the exception itself, by name": "raise exc",
    "a raise further in": 'if exc.errno:\n            raise GatewayError("failed") from None',
    "the traceback": 'logger.exception("failed")',
    "the traceback, of a logger that is an attribute": 'self._log.exception("failed")',
    "the traceback, of a logger made on the spot": 'logging.getLogger("x").exception("failed")',
    "exc_info": 'logger.warning("failed", exc_info=True)',
    "exc_info, of a logger that is an attribute": 'self._log.warning("failed", exc_info=exc)',
    "the traceback module": "return traceback.format_exc()",
    "the current exception": "return sys.exc_info()",
}
_HANDLER = "async def f():\n    try:\n        await g()\n    except Exception as exc:\n        {}\n"


@pytest.mark.parametrize("shape", list(PLANTED))
def test_the_reader_sees_each_way_of_taking_the_text(shape):
    assert _read("planted", _HANDLER.format(PLANTED[shape])).found


@pytest.mark.parametrize("line", ["import traceback", "import traceback as tb",
                                  "from traceback import format_exc", "from sys import exc_info",
                                  "from sys import exception as current"])
def test_the_reader_sees_the_printer_come_in_under_any_name(line):
    assert _read("planted", line).found
    assert _read("planted", f"def f():\n    {line}\n").found


@pytest.mark.parametrize("line", [
    'logger.warning("failed: %s", type(exc).__name__)',
    'logger.warning("failed: %s status=%s", type(exc).__name__, failure_status(exc))',
    "return SendResult(ok=False, error=failure_detail(exc))",
    "failed = without_text(exc)\n    raise failed",
    "return exc.errno == 2",
    "return None",
])
def test_the_reader_passes_the_class_and_the_status(line):
    assert _read("planted", _HANDLER.format(line)).found == []


def test_the_reader_follows_an_exception_into_a_helper():
    """The way around the rule: hand the exception to a function and take its text there."""
    helper = "def why(error: 'httpx.HTTPError') -> str:\n    return str(error)\n"
    assert _read("planted", helper).found == [("planted", "why", "str(error)")]


_ANSWERED = "async def f(self, client, url) -> {}:\n    resp = await client.get(url)\n    {}\n"

ANSWERS = {
    "the body": 'logger.warning("failed: %s", resp.text)',
    "a piece of it": 'logger.warning("failed: %s", resp.text[:200])',
    "the bytes": 'self._log.error("failed: %r", resp.content)',
    "a field of it": 'logger.warning("failed: %s", resp.json().get("description"))',
    "two names later": 'data = resp.json()\n    why = str(data.get("error") or "none")\n'
                       '    logger.warning("failed: %s", why)',
    "through a list": "why = []\n    for e in resp.json():\n        why.append(e)\n"
                      '    logger.info("failed: %s", "; ".join(why))',
    "in an f-string": 'logger.debug(f"failed: {resp.text}")',
    "where it was asked": 'logger.warning("failed: %s", resp.request.url)',
    "raised": "raise GatewayError(resp.text)",
    "raised, two names later": 'data = resp.json()\n    raise GatewayError(f"refused: {data}")',
    "returned in a field": "return SendResult(ok=False, error=resp.text)",
    "masked, in a log line": 'logger.warning("refused: %s", redact_token(resp.text, self._token))',
    "masked by a helper": 'ok, desc = _outcome(resp, token)\n    logger.warning("refused: %s", desc)',
    "masked by the other helper": 'logger.warning("refused: %s", failure_detail(exc, token=token))',
}


@pytest.mark.parametrize("shape", list(ANSWERS))
def test_the_reader_sees_an_answer_repeated_outside_a_handler(shape):
    assert _read("planted", _ANSWERED.format("object", ANSWERS[shape])).found


def test_the_reader_sees_an_answer_returned_as_the_reason():
    lines = 'said = resp.json().get("description")\n    return False, said'
    assert _read("planted", _ANSWERED.format('"tuple[bool, str]"', lines)).found
    assert not _read("planted", _ANSWERED.format('"tuple[bool, str]"', 'return bool(resp.text), ""')).found


@pytest.mark.parametrize("line", [
    'logger.warning("refused: status=%s bytes=%d", resp.status_code, len(resp.content))',
    'logger.warning("refused" if resp.json() else "empty")',
    "return resp.json()",
    "return SendResult(ok=False, error=redact_token(resp.text, self._token))",
    'logger.warning("another address: %s", key_sha(resp.json().get("url")))',
])
def test_the_reader_passes_what_only_measures_an_answer(line):
    assert _read("planted", _ANSWERED.format("object", line)).found == []
