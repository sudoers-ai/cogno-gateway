"""The pass that points every bot back at the live address: `cogno_gateway.telegram_webhook_sweep`.

What is held, each with its control: the same address writes nothing; a different one is registered
again with the channel's key and secret; a bot that fails never stops the others; an address of ours
that does not answer stops everything before the first read; and no line carries a token. Telegram is an
in-memory transport. Every token, key and id is invented."""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import httpx
import pytest

from cogno_gateway import TelegramWebhookRegistrar
from cogno_gateway import telegram_webhook_sweep as sweep
from cogno_gateway.failure import key_sha
from cogno_gateway.public_url import PublicUrls
from cogno_gateway.telegram_provisioning import telegram_webhook_url

BASE, DEAD = "https://live.example.test", "https://dead.example.test"
TOKEN_A, TOKEN_B, SECRET = "token-a-invented", "token-b-invented", "secret-invented"
LOGGER = "cogno_gateway.telegram_webhook_sweep"


def _row(tenant, token, key, *, provider="telegram", credentials=None):
    creds = {"token": token, "secret": SECRET} if credentials is None else credentials
    return SimpleNamespace(tenant_id=tenant, provider=provider, webhook_key=key, credentials=creds)


A, B = _row("tenant-a", TOKEN_A, "key-a"), _row("tenant-b", TOKEN_B, "key-b")


class _Channels:
    def __init__(self, *rows):
        self.rows = rows

    async def list_all_enabled(self):
        return list(self.rows)


class _Registrar:
    def __init__(self, result=(True, "")):
        self.calls, self.result = [], result

    async def register(self, *, token, webhook_key, secret):
        self.calls.append((token, webhook_key, secret))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def _reader(**answers):
    """token → ``(status, url)``, or an exception. Records who was asked."""
    asked: "list[str]" = []

    async def read(token):
        asked.append(token)
        answer = answers[token.split("-")[1]]
        if isinstance(answer, Exception):
            raise answer
        return answer
    return read, asked


async def _up(_url):
    return True


async def _down(_url):
    return False


async def _sweep(*rows, registrar=None, health=_up, public_url=BASE, fingerprint=None, **answers):
    registrar = registrar or _Registrar()
    read, asked = _reader(**answers)
    report = await sweep.sweep_once(_Channels(*rows), public_url=public_url, read_info=read,
                                    health=health, registrar_for=lambda base: registrar,
                                    fingerprint=fingerprint)
    return report, registrar.calls, asked


def _counts(report):
    return {outcome: n for outcome, n in report.outcomes.items() if n}


def _lines(caplog):
    return [r.getMessage() for r in caplog.records if r.name == LOGGER]


# ── one pass ─────────────────────────────────────────────────────────────────
async def test_a_bot_that_already_points_here_is_not_written(caplog):
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        report, calls, _ = await _sweep(A, a=(200, f"{BASE}/webhook/key-a"))
    assert calls == [] and _counts(report) == {sweep.OK: 1} and report.healed == 0
    assert _lines(caplog) == []                              # a healthy pass is silent, bot by bot


@pytest.mark.parametrize("current", [f"{DEAD}/webhook/key-a", f"{BASE}/webhook/key-b", ""])
async def test_a_bot_that_points_elsewhere_is_registered_again_with_its_key_and_secret(current):
    report, calls, _ = await _sweep(A, a=(200, current))
    assert calls == [(TOKEN_A, "key-a", SECRET)] and _counts(report) == {sweep.HEALED: 1}


async def test_a_revoked_token_is_skipped_and_the_others_are_still_healed(caplog):
    with caplog.at_level(logging.INFO, logger=LOGGER):
        report, calls, asked = await _sweep(A, B, a=(401, ""), b=(200, DEAD))
    assert asked == [TOKEN_A, TOKEN_B] and calls == [(TOKEN_B, "key-b", SECRET)]
    assert _counts(report) == {sweep.UNAUTHORIZED: 1, sweep.HEALED: 1}
    assert _lines(caplog) == [
        "event=telegram_webhook_heal outcome=unauthorized tenant_sha=- status=401",
        "event=telegram_webhook_heal outcome=healed tenant_sha=-"]
    assert [r.levelname for r in caplog.records if r.name == LOGGER] == ["WARNING", "INFO"]


@pytest.mark.parametrize("answer,extra", [
    (ConnectionError("words"), "step=read error=ConnectionError"),
    ((500, ""), "step=read status=500"),
])
async def test_a_read_that_fails_writes_nothing_and_the_pass_goes_on(caplog, answer, extra):
    with caplog.at_level(logging.INFO, logger=LOGGER):
        report, calls, _ = await _sweep(A, B, a=answer, b=(200, ""))
    assert calls == [(TOKEN_B, "key-b", SECRET)]
    assert _counts(report) == {sweep.FAILED: 1, sweep.HEALED: 1}
    assert _lines(caplog)[0] == f"event=telegram_webhook_heal outcome=failed tenant_sha=- {extra}"


@pytest.mark.parametrize("result,extra", [
    ((False, "Telegram's words"), "step=register"),
    (RuntimeError("words"), "step=register error=RuntimeError"),
])
async def test_a_registration_that_fails_is_reported_and_the_pass_goes_on(caplog, result, extra):
    with caplog.at_level(logging.INFO, logger=LOGGER):
        report, calls, _ = await _sweep(A, B, registrar=_Registrar(result), a=(200, ""),
                                        b=(200, ""))
    assert len(calls) == 2 and _counts(report) == {sweep.FAILED: 2}
    assert _lines(caplog)[0] == f"event=telegram_webhook_heal outcome=failed tenant_sha=- {extra}"


@pytest.mark.parametrize("health,public_url", [(_down, BASE), (_up, ""), (_up, None), (_up, "/")])
async def test_an_address_of_ours_that_does_not_answer_stops_it_before_the_first_read(
        caplog, health, public_url):
    with caplog.at_level(logging.INFO, logger=LOGGER):
        report, calls, asked = await _sweep(A, B, health=health, public_url=public_url,
                                            a=(200, DEAD), b=(200, DEAD))
    assert asked == [] == calls and _counts(report) == {sweep.PUBLIC_URL_DOWN: 1}
    assert _lines(caplog) == ["event=telegram_webhook_heal outcome=public_url_down channels=2"]


async def test_other_providers_are_not_touched_and_with_no_bot_our_address_is_not_asked():
    async def never(_url):
        raise AssertionError("nothing to sweep, nothing to prove")
    report, calls, asked = await _sweep(_row("tenant-a", TOKEN_A, "key-a", provider="whatsapp"),
                                        health=never)
    assert asked == [] == calls and _counts(report) == {}


@pytest.mark.parametrize("row", [
    _row("tenant-a", "", "key-a"), _row("tenant-a", TOKEN_A, ""), _row("tenant-a", TOKEN_A, None),
    _row("tenant-a", "", "key-a", credentials="{not json"),
    _row("tenant-a", "", "key-a", credentials="[1]"), _row("tenant-a", "", "key-a", credentials=7),
    SimpleNamespace(provider="Telegram"),
])
async def test_a_row_with_nothing_to_compare_is_skipped(row):
    report, calls, asked = await _sweep(row)
    assert asked == [] == calls and _counts(report) == {sweep.SKIPPED: 1}


async def test_credentials_are_read_from_a_mapping_or_from_its_json_text():
    text = _row("tenant-a", "", "key-a",
                credentials=json.dumps({"token": TOKEN_A, "secret": SECRET}))
    for row in (A, text):
        _, calls, _ = await _sweep(row, a=(200, ""))
        assert calls == [(TOKEN_A, "key-a", SECRET)]


# ── what a line says ─────────────────────────────────────────────────────────
async def test_a_tenant_is_named_by_the_digest_it_is_given_and_never_as_it_is(caplog):
    def broken(_tenant):
        raise ValueError("no digest")
    named = []
    for fingerprint in (lambda tenant: f"d{len(tenant)}", lambda tenant: "", broken, None):
        caplog.clear()
        with caplog.at_level(logging.INFO, logger=LOGGER):
            report, _, _ = await _sweep(A, fingerprint=fingerprint, a=(401, ""))
        assert _counts(report) == {sweep.UNAUTHORIZED: 1}
        assert "tenant-a" not in caplog.text
        named.append(_lines(caplog)[0].split("tenant_sha=")[1].split(" ")[0])
    assert named == ["d8", "-", "-", "-"]


async def test_no_line_of_any_outcome_carries_a_token_a_secret_or_an_address(caplog):
    leak = RuntimeError(f"GET https://api.telegram.org/bot{TOKEN_A}/getWebhookInfo failed")
    with caplog.at_level(logging.DEBUG):
        for answer in ((200, DEAD), (401, TOKEN_A), (500, TOKEN_A), leak):
            for result in ((True, ""), (False, f"bad {TOKEN_A} {SECRET}"), leak):
                await _sweep(A, registrar=_Registrar(result), a=answer)
        await _sweep(A, health=_down)
        await _sweep(_row("tenant-a", "", "key-a"))
    lines = _lines(caplog)
    assert len(lines) == 14                                  # the control: every outcome spoke
    assert {line.split("outcome=")[1].split(" ")[0] for line in lines} \
        == set(sweep.OUTCOMES) - {sweep.OK}
    for line in lines:
        assert not any(word in line for word in (TOKEN_A, SECRET, "://", "/bot", "example")), line


# ── the pass a scheduler runs ────────────────────────────────────────────────
async def test_a_refused_registration_is_told_by_its_status_and_the_digest_of_its_key(caplog):
    """On the registrar's line, as on any registration. The reason Telegram gives is on neither, nor the token."""
    async def refuse(request):
        return httpx.Response(400, json={"ok": False, "description": "Bad Request: reason from Telegram"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as client:
        with caplog.at_level(logging.INFO, logger="cogno_gateway"):
            await sweep.sweep_once(
                _Channels(A), public_url=BASE, read_info=_reader(a=(200, DEAD))[0], health=_up,
                registrar_for=lambda base: TelegramWebhookRegistrar(webhook_base=base, client=client))
    ours = [r.getMessage() for r in caplog.records if r.name.startswith("cogno_gateway")]
    assert ours == [f"event=telegram_setwebhook_failed key_sha={key_sha('key-a')} status=400",
                    "event=telegram_webhook_heal outcome=failed tenant_sha=- step=register"]


async def test_the_address_is_asked_for_on_every_pass_and_the_registrar_is_built_on_it(caplog):
    """The address changes between two passes of one process: the second heals the bot onto it."""
    answer = {"tunnels": [{"public_url": BASE, "proto": "https", "config": {"addr": "x:8080"}}]}
    urls = PublicUrls(fetch=lambda base, timeout: answer, agent_api="http://agent.example.test")
    read, _ = _reader(a=(200, f"{BASE}/webhook/key-a"))
    registrar, built, proved = _Registrar(), [], []

    async def health(url):
        proved.append(url)
        return True

    def on(base):
        built.append(base)
        return registrar

    async def once():
        return await sweep.sweep_pass(_Channels(A), read_info=read, health=health, registrar_for=on,
                                      resolve=lambda: urls.resolved_url(8080, (), env={
                                          "NGROK_API": "http://agent.example.test"}))
    with caplog.at_level(logging.INFO, logger=LOGGER):
        first = await once()
        answer["tunnels"][0]["public_url"] = "https://new.example.test"
        second = await once()
    assert (first.healed, second.healed) == (0, 1)
    assert proved == built == [BASE, "https://new.example.test"]
    assert [line for line in _lines(caplog) if "swept" in line] == [
        "event=telegram_webhook_sweep_swept source=ngrok healed=0",
        "event=telegram_webhook_sweep_swept source=ngrok healed=1"]


async def test_the_pass_proves_our_address_with_the_packages_own_probe(fake_httpx):
    from tests.conftest import FakeResponse
    read, asked = _reader(a=(200, f"{BASE}/webhook/key-a"))

    async def once():
        return await sweep.sweep_pass(_Channels(A), read_info=read, resolve=lambda: (BASE, "env"))
    fake_httpx.request = lambda self, method, url, **kw: self.get(url, **kw)
    try:
        fake_httpx.routes = {"/health": FakeResponse(status=503)}
        assert _counts(await once()) == {sweep.PUBLIC_URL_DOWN: 1} and asked == []
        fake_httpx.routes = {"/health": FakeResponse(status=200)}
        assert _counts(await once()) == {sweep.OK: 1} and asked == [TOKEN_A]
    finally:
        del fake_httpx.request
    assert await sweep.public_url_answers("") is False       # nothing to ask is not an answer


# ── the real reader and the real registrar, over an in-memory Telegram ───────
class _Telegram:
    def __init__(self, **urls):
        self.urls, self.written = urls, []

    def __call__(self, request):
        token, method = request.url.path.removeprefix("/bot").split("/")
        name = token.split("-")[1]
        if name not in self.urls:
            return httpx.Response(401, json={"ok": False, "error_code": 401})
        if method == "getWebhookInfo":
            return httpx.Response(200, json={"ok": True, "result": {"url": self.urls[name]}})
        self.written.append(json.loads(request.content))
        self.urls[name] = self.written[-1]["url"]
        return httpx.Response(200, json={"ok": True, "result": True})


async def test_end_to_end_a_pass_heals_once_and_the_next_writes_nothing():
    telegram = _Telegram(b=f"{DEAD}/webhook/key-b")
    async with httpx.AsyncClient(transport=httpx.MockTransport(telegram)) as client:
        def on(base):
            return TelegramWebhookRegistrar(webhook_base=base, client=client)

        async def once():
            return _counts(await sweep.sweep_once(
                _Channels(A, B), public_url=f"{BASE}/", health=_up, registrar_for=on,
                read_info=sweep.http_info_reader(client=client)))
        assert await once() == {sweep.UNAUTHORIZED: 1, sweep.HEALED: 1}
        assert telegram.urls["b"] == f"{BASE}/webhook/key-b" == telegram_webhook_url(BASE, "key-b")
        assert telegram.written[0]["secret_token"] == SECRET     # kept, not reset
        assert await once() == {sweep.UNAUTHORIZED: 1, sweep.OK: 1}
        assert len(telegram.written) == 1


@pytest.mark.parametrize("response,expected", [
    (httpx.Response(200, json={"ok": True, "result": {"url": BASE}}), (200, BASE)),
    (httpx.Response(200, json={"ok": True, "result": {}}), (200, "")),
    (httpx.Response(200, json={"ok": True, "result": "x"}), (200, "")),
    (httpx.Response(200, json=[1]), (200, "")),
    (httpx.Response(200), (200, "")),
    (httpx.Response(401, json={"ok": False}), (401, "")),
    (httpx.Response(302, headers={"location": DEAD}), (302, "")),
])
async def test_the_reader_answers_the_status_and_the_url(response, expected):
    seen: "list[str]" = []

    def handle(request):
        seen.append(str(request.url))
        return response
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        read = sweep.http_info_reader(api_base="https://proxy.example.test/", client=client)
        assert await read(TOKEN_A) == expected
    assert seen == [f"https://proxy.example.test/bot{TOKEN_A}/getWebhookInfo"]


async def test_with_no_client_the_reader_builds_the_packages_own(fake_httpx):
    from tests.conftest import FakeResponse
    fake_httpx.routes = {"getWebhookInfo": FakeResponse({"result": {"url": BASE}}, content=b"{}")}
    assert await sweep.http_info_reader()(TOKEN_A) == (200, BASE)
    assert fake_httpx.calls[0]["url"] == f"{sweep.TELEGRAM_API}/bot{TOKEN_A}/getWebhookInfo"


def test_the_default_registrar_is_built_on_the_address_of_the_pass():
    registrar = sweep.registrar_on(f"{BASE}/")
    assert isinstance(registrar, TelegramWebhookRegistrar) and registrar._webhook_base == BASE


# ── the cadence ──────────────────────────────────────────────────────────────
def test_the_interval(monkeypatch):
    name = sweep.INTERVAL_ENV
    assert sweep.sweep_interval_s({}) == 900.0 and sweep.sweep_enabled({}) is True
    assert sweep.sweep_interval_s({name: "60"}) == 60.0
    for off in ("0", "-1"):
        assert sweep.sweep_enabled({name: off}) is False
    with pytest.raises(ValueError):
        sweep.sweep_interval_s({name: "fifteen"})
    assert sweep.sweep_interval_s({"EX_EVERY": "5"}, name="EX_EVERY") == 5.0
    assert sweep.sweep_enabled({}, default=0.0) is False
    monkeypatch.setenv(name, "30")
    assert sweep.sweep_interval_s() == 30.0
