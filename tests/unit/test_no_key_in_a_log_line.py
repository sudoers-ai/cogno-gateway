"""No log line of this package has a secret in it, nor the words of whoever answered.

A line names a webhook key, and an address, by a digest, and a provider's answer by its status. What the provider
said goes to the caller, who asked for it.

The first half drives the calls that register an address and reads every record they leave. The second reads
the source of every log call of the package, for a secret that comes in by its name.
"""

from __future__ import annotations

import ast
import hashlib
import logging
from pathlib import Path

import httpx
import pytest

import cogno_gateway
from cogno_gateway.failure import key_sha
from cogno_gateway.provisioning import EvolutionWhatsAppProvisioner
from cogno_gateway.telegram_provisioning import TelegramWebhookRegistrar

PKG = Path(cogno_gateway.__file__).parent

#: Planted. ``MIDDLE`` is what a leak would show.
MIDDLE = "PLANTEDk3yPart"
KEY = f"hook-{MIDDLE}-1"
WORDS = "PLANTEDwords"
BASE = "https://pub.invalid"
DOOR = f"{BASE}/webhook/{KEY}"
#: A provider's description, with the planted words in it.
SAID = f"Bad webhook: {WORDS} at {DOOR}"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:12]


class Answer:
    def __init__(self, status_code: int, body: object) -> None:
        self.status_code, self._body = status_code, body

    def json(self) -> object:
        return self._body


class Client:
    """Answers, or raises, what it was given for the end of an address."""

    def __init__(self, **answers: object) -> None:
        self._answers = answers

    async def request(self, method: str, url: str, **_: object) -> Answer:
        for name, answer in self._answers.items():
            if name in url:
                if isinstance(answer, Exception):
                    raise answer
                return answer                      # type: ignore[return-value]
        return Answer(200, {})

    async def post(self, url: str, **_: object) -> Answer:
        return await self.request("POST", url)


@pytest.fixture
def lines(caplog):
    for name in (None, "cogno_gateway"):
        caplog.set_level(logging.DEBUG, logger=name)

    def read() -> "list[str]":
        for record in caplog.records:
            shown = f"{record.getMessage()} {record.args!r} {record.exc_info!r}"
            assert MIDDLE not in shown and WORDS not in shown
        return [f"{r.levelname} {r.getMessage()}" for r in caplog.records]
    return read


def registrar(**answers: object) -> TelegramWebhookRegistrar:
    return TelegramWebhookRegistrar(webhook_base=BASE, client=Client(**answers))


# ── the calls ─────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("status, body, said", [
    (400, {"ok": False, "description": SAID}, SAID), (200, {"ok": False}, "HTTP 200"), (502, {}, "HTTP 502")],
    ids=["refused", "refused with no words", "a proxy"])
async def test_a_refused_registration_names_the_key_by_its_digest(lines, status, body, said):
    answer = await registrar(setWebhook=Answer(status, body)).register(token="1:t", webhook_key=KEY, secret="s")
    assert answer == (False, said)                 # the caller asked, and is told
    assert lines() == [f"WARNING event=telegram_setwebhook_failed key_sha={sha(KEY)} status={status}"]


async def test_a_registration_that_raises_names_the_key_by_its_digest(lines):
    answer = await registrar(setWebhook=httpx.ConnectError(SAID)).register(token="1:t", webhook_key=KEY, secret="s")
    assert answer == (False, "setWebhook request failed: ConnectError")
    assert lines() == [f"WARNING event=telegram_setwebhook_error key_sha={sha(KEY)} error=ConnectError"]


async def test_a_refused_removal_says_its_status(lines):
    client = registrar(deleteWebhook=Answer(404, {"ok": False, "description": SAID}))
    assert await client.unregister(token="1:t") == (False, SAID)
    assert lines() == ["WARNING event=telegram_deletewebhook_failed status=404"]


async def test_a_registration_that_was_taken_leaves_no_line(lines):
    assert await registrar(setWebhook=Answer(200, {"ok": True})).register(
        token="1:t", webhook_key=KEY, secret="s") == (True, "")
    assert lines() == []


@pytest.mark.parametrize("held, named", [(f"https://old.invalid/{WORDS}/{KEY}", None), ("", "-"), (None, "-"),
                                         ({"url": DOOR}, None)], ids=["another", "blank", "none", "not a text"])
async def test_an_address_that_is_not_ours_is_named_by_its_digest(lines, held, named):
    """And so is ours: the caller gets the address, and the line two digests."""
    evolution = EvolutionWhatsAppProvisioner(
        base_url="http://evo.invalid", api_key="k", webhook_base=BASE, webhook_path_template=f"/webhook/{KEY}",
        client=Client(connectionState=Answer(200, {"instance": {"state": "open"}}), find=Answer(200, {"url": held})))
    status = await evolution.probe("acme")
    assert status.webhook_ok is False and status.webhook_url == held        # the caller asked, and is told
    assert lines() == [f"WARNING event=webhook_stale instance=acme reason=url "
                       f"actual_sha={named or sha(str(held))} expected_sha={sha(DOOR)}"]


async def test_an_address_of_ours_with_another_secret(lines):
    evolution = EvolutionWhatsAppProvisioner(
        base_url="http://evo.invalid", api_key="k", webhook_base=BASE, webhook_path_template=f"/webhook/{KEY}",
        webhook_secret=f"s-{MIDDLE}",
        client=Client(connectionState=Answer(200, {"state": "open"}),
                      find=Answer(200, {"url": DOOR, "headers": {"apikey": f"other-{MIDDLE}"}})))
    assert (await evolution.probe("acme")).webhook_ok is False
    assert lines() == [f"WARNING event=webhook_stale instance=acme reason=auth_header "
                       f"actual_sha={sha(DOOR)} expected_sha={sha(DOOR)}"]


def test_the_digest_of_a_key():
    assert key_sha("door") == "2534e2de1dec" == sha("door")
    assert key_sha(KEY) != key_sha(KEY + " ") and len(key_sha("\ud800")) == 12
    assert [key_sha(blank) for blank in ("", None)] == ["-", "-"] and key_sha(5) == sha("5")      # never raises


# ── the source ────────────────────────────────────────────────────────────────
#: What a secret is called here. An address of a webhook counts as one.
SECRETS = {"token", "key", "webhook_key", "secret", "webhook_secret", "apikey", "api_key", "password", "auth",
           "authorization", "headers", "credentials", "webhook_url"}
#: Calls that make a text, or an address, out of what they are given. Any other gives back something else.
MAKES_A_TEXT = {"str", "repr", "format", "join", "strip", "rstrip", "lstrip", "lower", "quote", "unquote", "dumps",
                "replace", "dict", "list", "tuple", "get"}
LEVELS = {"debug", "info", "warning", "error", "critical", "exception", "log"}


def last_name(node: ast.AST) -> str:
    return node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", "")


def is_secret(name: str) -> bool:
    return name.strip("_").lower() in SECRETS


class Secrets:
    """The names of one function that hold a secret: those that say so, and those one was assigned to."""

    def __init__(self, fn: ast.AST) -> None:
        self.names: "set[str]" = set()
        known = -1
        while known != len(self.names):
            known = len(self.names)
            for node in ast.walk(fn):
                if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    if self.holds(node.value):
                        self.names |= {n.id for t in targets for n in ast.walk(t) if isinstance(n, ast.Name)}

    def holds(self, node: ast.AST) -> bool:
        if isinstance(node, (ast.Compare, ast.Constant)) or (
                isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not)):
            return False
        if isinstance(node, ast.Call):
            called = last_name(node.func)
            if called.endswith("webhook_url"):
                return True
            inside = [*node.args, *(k.value for k in node.keywords)]
            inside += [node.func.value] if isinstance(node.func, ast.Attribute) else []
            return called in MAKES_A_TEXT and any(map(self.holds, inside))
        if isinstance(node, ast.IfExp):
            return self.holds(node.body) or self.holds(node.orelse)
        if isinstance(node, ast.Name):
            return is_secret(node.id) or node.id in self.names
        if isinstance(node, ast.Attribute):
            return is_secret(node.attr)
        return any(map(self.holds, ast.iter_child_nodes(node)))


def secrets_in_lines(source: str) -> "tuple[int, list[str]]":
    """How many log calls there are in ``source``, and the arguments of theirs that hold a secret."""
    calls, found = 0, []
    tree = ast.parse(source)
    scopes = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))] or [tree]
    for scope in scopes:
        secrets = Secrets(scope)
        for node in ast.walk(scope):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in LEVELS \
                    and "log" in last_name(node.func.value).lower():
                calls += 1
                found += [ast.unparse(a) for a in [*node.args, *(k.value for k in node.keywords)] if secrets.holds(a)]
    return calls, found


def test_no_line_of_the_package_takes_a_secret():
    read = {path.relative_to(PKG).as_posix(): secrets_in_lines(path.read_text(encoding="utf-8"))
            for path in sorted(PKG.rglob("*.py"))}
    assert sum(calls for calls, _ in read.values()) >= 100, "the reader is not reading the package"
    assert {name: found for name, (_, found) in read.items() if found} == {}, "name it by key_sha"


@pytest.mark.parametrize("line", [
    'logger.warning("key=%s", webhook_key)',
    'logger.warning(f"key={self._key}")',
    'self._log.info("key=%s" % cfg.token)',
    'logger.debug("sent %s", {"apikey": secret})',
    'logger.warning("to %s", self._webhook_url(account))',
    'logger.warning("to %s", telegram_webhook_url(base, name))',
    'where = str(token)\n    logger.warning("to %s", where)',
    'expected = self._webhook_url(account)\n    logger.warning("expected=%s", expected)',
    'logger.warning("key=%s", webhook_key[:4])',
    'logger.warning("key=%s", webhook_key or "-")',
    'logger.warning("sent %s", headers.get("apikey"))',
    'logger.warning("x", extra={"k": api_key})'],
    ids=["a name", "an attribute", "a percent", "a dict", "an address", "an address made here", "through a name",
         "an address through a name", "a piece", "or a dash", "a header", "extra"])
def test_the_reader_sees_a_secret_however_it_comes_in(line):
    assert secrets_in_lines(f"def f(self, webhook_key):\n    {line}\n")[1]


@pytest.mark.parametrize("line", [
    'logger.warning("key_sha=%s", key_sha(webhook_key))', 'logger.warning("key_sha=%s", log_sha(key, self._digest))',
    'logger.warning("chars=%d", len(token))', 'logger.warning("secret=%s", "yes" if secret else "no")',
    'logger.warning("key=missing")', 'answer = await ask(token)\n    logger.warning("status=%d", answer.status_code)',
    'logger.warning("same=%s", key == token)'],
    ids=["a digest", "the host's digest", "a length", "whether there is one", "a word", "an answer", "a comparison"])
def test_the_reader_passes_what_gives_none_of_it(line):
    assert secrets_in_lines(f"async def f(self, webhook_key):\n    {line}\n") == (1, [])
