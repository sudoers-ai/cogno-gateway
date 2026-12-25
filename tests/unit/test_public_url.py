"""The address providers deliver to, live or advertised: `cogno_gateway.public_url`.

No test opens a connection: the tunnel agent is a function, the clock is moved and a background refresh
is held until the test runs it. Every address is invented."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import pathlib
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from cogno_gateway import public_url as pu
from cogno_gateway.public_url import (PublicUrls, advertised_url, fetch_tunnels, main,
                                      pick_named_tunnel, pick_tunnel, probe_url)

ROOT = pathlib.Path(__file__).resolve().parents[2]
API_ENVS, SITE_ENVS, DOOR_ENVS = ("EX_API_URL", "EX_SITE_URL"), ("EX_SITE_URL",), ("EX_DOOR_URL",)
API_PORT, SITE_PORT = "8080", "9090"
API_OLD, SITE_OLD = "https://api-old.example.test", "https://site-old.example.test"
API_A, SITE_A = "https://api-a.example.test", "https://site-a.example.test"
API_B, SITE_B = "https://api-b.example.test", "https://site-b.example.test"
DOOR_A, DOOR_B = "https://door-a.example.test", "https://door-b.example.test"


def _t(url, port, *, proto="https", name=None):
    tunnel = {"public_url": url, "proto": proto, "config": {"addr": f"http://localhost:{port}"}}
    return tunnel if name is None else {**tunnel, "name": name}


def _answer(api, site, door=None):
    """What the agent serves; the door, when there is one, comes FIRST and shares the API's port."""
    first = [] if door is None else [_t(door, API_PORT, name="door")]
    return {"tunnels": [*first, _t(api, API_PORT, name="api"), _t(site, SITE_PORT, name="site")]}


class _Agent:
    """The tunnel agent. ``answer`` is swapped by a test (a rotation); ``None`` is no answer."""

    def __init__(self) -> None:
        self.answer = _answer(API_A, SITE_A)
        self.asked: "list[tuple[str, float]]" = []

    def __call__(self, base, timeout):
        self.asked.append((base, timeout))
        return self.answer


class _Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class _Spawner:
    """Holds every refresh a reader starts; the test runs them when it chooses."""

    def __init__(self) -> None:
        self.pending: "list" = []
        self.started = 0

    def __call__(self, fn) -> None:
        self.started += 1
        self.pending.append(fn)

    def run(self) -> None:
        while self.pending:
            self.pending.pop(0)()


class _World:
    def __init__(self) -> None:
        self.agent, self.clock, self.spawner = _Agent(), _Clock(), _Spawner()
        self.urls = PublicUrls(skip_tunnels=("door",), fetch=self.agent, clock=self.clock,
                               spawn=self.spawner)

    def api(self):
        return self.urls.link_base(API_PORT, API_ENVS)

    def site(self):
        return self.urls.link_base(SITE_PORT, SITE_ENVS)

    def live_site(self):
        return self.urls.live_link_base(SITE_PORT)

    def door(self):
        return self.urls.named_link_base("door", DOOR_ENVS, fallback=self.api)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for name in (*API_ENVS, *DOOR_ENVS, pu.NGROK_API_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("EX_API_URL", API_OLD)
    monkeypatch.setenv("EX_SITE_URL", SITE_OLD)


@pytest.fixture
def world():
    w = _World()
    w.urls.warm_cache()
    return w


@pytest.fixture
def no_agent(monkeypatch):
    monkeypatch.setenv(pu.NGROK_API_ENV, pu.NGROK_API_OFF)
    return _World()


# ── the advertised address ───────────────────────────────────────────────────
@pytest.mark.parametrize("env,expected", [
    ({}, ""),
    ({"EX_SITE_URL": "https://b"}, "https://b"),
    ({"EX_API_URL": "https://a", "EX_SITE_URL": "https://b"}, "https://a"),
    ({"EX_API_URL": "  ", "EX_SITE_URL": "https://b"}, "https://b"),
    ({"EX_API_URL": " https://a// "}, "https://a"),
    ({"EX_API_URL": None}, ""),
])
def test_the_first_variable_that_says_something_is_the_address(env, expected):
    assert advertised_url(API_ENVS, env) == expected


def test_with_no_env_given_the_process_is_read():
    assert advertised_url(API_ENVS) == API_OLD


# ── the probe: three states ──────────────────────────────────────────────────
class _Client:
    def __init__(self, result, seen):
        self.result, self.seen = result, seen

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def request(self, method, url, **kw):
        self.seen.append((method, url))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def _factory(result):
    seen: "list" = []

    def build(**kw):
        seen.append(kw)
        return _Client(result, seen)
    return build, seen


class _Status:
    def __init__(self, code):
        self.status_code = code


async def test_nothing_to_ask_is_unknown_and_never_a_failure(caplog):
    build, seen = _factory(_Status(200))
    for blank in ("", "  ", None, "/"):
        assert await probe_url(blank, client_factory=build) is None
    assert seen == [] and caplog.records == []


@pytest.mark.parametrize("code,expected", [(200, True), (204, True), (302, False), (404, False),
                                           (502, False)])
async def test_an_address_answers_when_its_health_check_is_a_2xx(code, expected):
    build, seen = _factory(_Status(code))
    assert await probe_url(f"{API_A}/", client_factory=build, timeout=4.0) is expected
    assert seen == [{"timeout": 4.0}, ("GET", f"{API_A}/health")]


async def test_a_call_that_fails_is_an_address_that_does_not_answer(caplog):
    build, _ = _factory(RuntimeError("the reason, in words"))
    with caplog.at_level(logging.WARNING, logger="cogno_gateway.public_url"):
        assert await probe_url(API_A, client_factory=build) is False
    assert [r.getMessage() for r in caplog.records] == [
        f"event=public_url_unreachable url={API_A} error=RuntimeError"]


async def test_an_answer_with_no_status_is_not_an_answer():
    build, _ = _factory(object())
    assert await probe_url(API_A, client_factory=build) is False


async def test_the_default_client_is_the_one_every_adapter_uses(monkeypatch):
    from cogno_gateway import net
    build, seen = _factory(_Status(200))
    monkeypatch.setattr(net, "build_async_client", build)
    assert await probe_url(API_A, health_path="/live") is True
    assert seen == [{"timeout": pu.PROBE_TIMEOUT_S}, ("GET", f"{API_A}/live")]


# ── which tunnel is ours ─────────────────────────────────────────────────────
JUNK = (None, "", [], {}, 7, {"tunnels": "x"}, {"tunnels": None}, {"tunnels": [None, 3]},
        {"tunnels": [{"proto": "https", "config": "x"}]})


@pytest.mark.parametrize("answer,expected", [
    (_answer(API_A, SITE_A), API_A),
    ({"tunnels": [_t("http://api-a.example.test", API_PORT, proto="http")]}, ""),
    ({"tunnels": [_t(API_A, "7070")]}, ""),
    ({"tunnels": [_t("http://x.example.test", API_PORT, proto="http"), _t(API_A, API_PORT)]}, API_A),
    ({"tunnels": [_t(API_A + "/", API_PORT)]}, API_A),
    ({"tunnels": [_t(None, API_PORT)]}, ""),
    *((junk, "") for junk in JUNK),
])
def test_the_tunnel_of_a_port_is_the_first_https_one_on_it(answer, expected):
    assert pick_tunnel(answer, API_PORT) == expected
    assert pick_tunnel(answer, int(API_PORT)) == expected


def test_a_tunnel_that_shares_the_port_is_passed_over_by_name():
    answer = _answer(API_A, SITE_A, DOOR_A)
    assert pick_tunnel(answer, API_PORT) == DOOR_A                       # the first one, unnamed
    assert pick_tunnel(answer, API_PORT, skip=("door",)) == API_A
    assert pick_tunnel(answer, API_PORT, skip=("door", "api")) == ""


def test_the_tunnel_of_a_name():
    answer = _answer(API_A, SITE_A, DOOR_A)
    assert pick_named_tunnel(answer, "door") == DOOR_A
    assert pick_named_tunnel(answer, "site") == SITE_A
    assert pick_named_tunnel(answer, "absent") == ""
    assert pick_named_tunnel({"tunnels": [_t(API_A, API_PORT, proto="http", name="door")]},
                             "door") == ""
    for junk in JUNK:
        assert pick_named_tunnel(junk, "door") == ""


# ── one ask of the agent ─────────────────────────────────────────────────────
def test_the_agent_is_asked_for_its_tunnels(monkeypatch):
    import urllib.request
    asked: "list" = []

    def urlopen(url, timeout):
        asked.append((url, timeout))
        return io.BytesIO(json.dumps(_answer(API_A, SITE_A)).encode())
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    assert fetch_tunnels("http://agent.example.test/api", 2.0) == _answer(API_A, SITE_A)
    assert asked == [("http://agent.example.test/api/tunnels", 2.0)]
    assert fetch_tunnels("", 2.0) is None and len(asked) == 1            # no agent: nothing asked


@pytest.mark.parametrize("answer", [OSError("refused"), b"<html>not json</html>"])
def test_an_agent_that_does_not_answer_is_no_answer(monkeypatch, answer):
    import urllib.request

    def urlopen(url, timeout):
        if isinstance(answer, Exception):
            raise answer
        return io.BytesIO(answer)
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    assert fetch_tunnels("http://agent.example.test/api", 2.0) is None


def test_where_the_agent_answers(monkeypatch):
    urls = PublicUrls()
    assert urls.agent_base() == pu.NGROK_API_DEFAULT
    assert PublicUrls(agent_api="http://box.example.test/api/").agent_base() \
        == "http://box.example.test/api"
    monkeypatch.setenv(pu.NGROK_API_ENV, " http://process.example.test/api/ ")
    assert urls.agent_base() == "http://process.example.test/api"
    assert urls.agent_base(env={}) == "http://process.example.test/api"  # an env that says nothing
    assert urls.agent_base(env={pu.NGROK_API_ENV: "http://env.example.test"}) \
        == "http://env.example.test"
    assert urls.agent_base("http://arg.example.test/", {pu.NGROK_API_ENV: "http://env.example.test"}) \
        == "http://arg.example.test"
    monkeypatch.setenv(pu.NGROK_API_ENV, " OFF ")
    assert urls.agent_base() == "" == urls.agent_base(env={})
    monkeypatch.setenv("EX_AGENT", "http://renamed.example.test")
    assert PublicUrls(agent_api_env="EX_AGENT").agent_base() == "http://renamed.example.test"


# ── asked now (a sweep, a script) ────────────────────────────────────────────
def test_the_live_address_wins_and_the_variables_are_the_fallback():
    w = _World()
    assert w.urls.live_url(API_PORT) == API_A
    assert w.urls.resolved_url(API_PORT, API_ENVS) == (API_A, "ngrok")
    w.agent.answer = None
    assert w.urls.live_url(API_PORT) == ""
    assert w.urls.resolved_url(API_PORT, API_ENVS) == (API_OLD, "env")
    assert w.urls.resolved_url(API_PORT, API_ENVS, env={"EX_SITE_URL": "https://b"}) \
        == ("https://b", "env")
    assert w.urls.resolved_url(API_PORT, API_ENVS, env={}) == ("", "none")
    assert len(w.agent.asked) == 6 and w.spawner.started == 0            # asked each time, no cache


@pytest.mark.parametrize("bad", ["http://api-a.example.test", "https://api-a.example.test/path?q=1",
                                 "https://a b.example.test", "https://", "ftp://x", "https://x:123456"])
def test_an_answer_of_another_shape_is_no_tunnel(bad):
    w = _World()
    w.agent.answer = {"tunnels": [_t(bad, API_PORT), _t(bad, API_PORT, name="door")]}
    assert w.urls.live_url(API_PORT) == ""
    w.urls.warm_cache()
    assert w.api() == API_OLD and w.door() == API_OLD


def test_an_address_with_a_port_is_a_tunnel():
    w = _World()
    w.agent.answer = {"tunnels": [_t("https://api-a.example.test:8443", API_PORT)]}
    assert w.urls.live_url(API_PORT) == "https://api-a.example.test:8443"


# ── the readers that run per message ─────────────────────────────────────────
def test_a_live_answer_is_the_link(world):
    assert (world.api(), world.site(), world.live_site()) == (API_A, SITE_A, SITE_A)
    assert world.agent.asked == [(pu.NGROK_API_DEFAULT, 3.0)]            # the warm-up, and no more


def test_a_rotation_is_followed_by_the_next_call_once_the_refresh_lands(world):
    world.agent.answer = _answer(API_B, SITE_B)
    world.clock.t += pu.LINK_CACHE_S / 2                                 # inside the window: no ask
    assert (world.api(), world.site()) == (API_A, SITE_A) and world.spawner.started == 0
    world.clock.t += pu.LINK_CACHE_S                                     # past it: the cache AT ONCE
    assert (world.api(), world.site()) == (API_A, SITE_A)
    assert len(world.agent.asked) == 1 and world.spawner.started == 1    # …and ONE refresh started
    world.spawner.run()
    assert world.agent.asked[1:] == [(pu.NGROK_API_DEFAULT, pu.LINK_TIMEOUT_S)]
    assert (world.api(), world.site(), world.live_site()) == (API_B, SITE_B, SITE_B)


def test_a_failing_refresh_keeps_the_last_good_link_and_then_the_variables(world):
    good_at = world.clock.t
    world.agent.answer = None
    world.clock.t += pu.LINK_CACHE_S + 1
    assert world.api() == API_A
    world.spawner.run()                                                  # it fails…
    assert (world.api(), world.live_site()) == (API_A, SITE_A)           # …the last good one stays
    world.clock.t = good_at + pu.LINK_MAX_AGE_S - 1
    assert world.api() == API_A
    world.spawner.run()
    world.clock.t = good_at + pu.LINK_MAX_AGE_S                          # too old to say
    assert (world.api(), world.site(), world.live_site()) == (API_OLD, SITE_OLD, "")
    world.agent.answer = _answer(API_B, SITE_B)
    world.clock.t += pu.LINK_CACHE_S + 1
    assert world.api() == API_OLD                                        # until the refresh lands
    world.spawner.run()
    assert world.api() == API_B


def test_a_quiet_process_serves_its_last_good_link_and_refreshes(world):
    world.agent.answer = _answer(API_B, SITE_B)
    world.clock.t += 10 * pu.LINK_MAX_AGE_S
    assert world.api() == API_A                                          # no refresh has FAILED
    world.spawner.run()
    assert world.api() == API_B


def test_no_tunnel_on_the_port_is_believed_at_once(world):
    world.agent.answer = {"tunnels": []}
    world.clock.t += pu.LINK_CACHE_S
    world.api()
    world.spawner.run()
    assert world.api() == API_OLD


def test_a_cold_cache_answers_the_variables_and_never_waits():
    w = _World()
    assert w.api() == API_OLD and w.live_site() == ""
    assert w.agent.asked == [] and w.spawner.started == 1
    w.agent.answer = None                                                # and the first ask fails
    w.spawner.run()
    assert w.api() == API_OLD and w.spawner.started == 1                 # not asked again so soon
    w.clock.t += pu.LINK_CACHE_S
    assert w.api() == API_OLD and w.spawner.started == 2


def test_concurrent_readers_start_exactly_one_refresh(world):
    world.clock.t += pu.LINK_CACHE_S + 1
    barrier = threading.Barrier(16)

    def read(_):
        barrier.wait()
        return world.api(), world.site(), world.live_site()
    with ThreadPoolExecutor(16) as pool:
        assert set(pool.map(read, range(16))) == {(API_A, SITE_A, SITE_A)}
    assert world.spawner.started == 1
    world.spawner.run()
    world.clock.t += pu.LINK_CACHE_S + 1                                 # the mark was freed
    world.api()
    assert world.spawner.started == 2


def test_a_slow_agent_never_holds_the_loop(world):
    """The refresh runs on the REAL daemon thread and waits on the agent; the reader answers the last
    address meanwhile, and another coroutine keeps running."""
    hold, entered, landed = threading.Event(), threading.Event(), threading.Event()

    def slow(base, timeout):
        entered.set()
        hold.wait(5.0)
        return _answer(API_B, SITE_B)

    def spawn(fn):
        def run():
            try:
                fn()
            finally:
                landed.set()
        pu.start_daemon(run)
    world.urls.fetch, world.urls.spawn = slow, spawn
    world.clock.t += pu.LINK_CACHE_S + 1

    async def turn():
        ticks = 0

        async def another():
            nonlocal ticks
            while True:
                ticks += 1
                await asyncio.sleep(0)
        other = asyncio.create_task(another())
        first = world.api()
        assert await asyncio.to_thread(entered.wait, 5.0)
        during, before = world.api(), ticks
        await asyncio.sleep(0.01)
        other.cancel()
        return first, during, ticks - before, landed.is_set()
    first, during, advanced, done = asyncio.run(turn())
    assert first == during == API_A and advanced > 0 and done is False
    hold.set()
    assert landed.wait(5.0) and world.api() == API_B


def test_a_refresh_that_cannot_start_or_that_blows_up_is_a_stale_cache_and_no_error(world):
    def no_thread(fn):
        raise RuntimeError("can't start new thread")

    def broken(base, timeout):
        raise RuntimeError("the agent's client broke")
    world.clock.t += pu.LINK_CACHE_S + 1
    world.urls.spawn = no_thread
    assert world.api() == API_A
    world.urls.spawn, world.urls.fetch = world.spawner, broken           # and the mark was freed
    assert world.api() == API_A and world.spawner.started == 1
    world.spawner.run()
    assert world.api() == API_A


def test_the_warm_up_asks_once_and_with_no_agent_asks_never(world, monkeypatch):
    world.urls.warm_cache()                                              # already warm
    assert len(world.agent.asked) == 1
    world.clock.t += pu.LINK_CACHE_S + 1
    world.urls.warm_cache()
    assert len(world.agent.asked) == 2
    world.urls.clear_cache()
    monkeypatch.setenv(pu.NGROK_API_ENV, pu.NGROK_API_OFF)
    world.urls.warm_cache()
    assert len(world.agent.asked) == 2


def test_with_no_agent_the_variables_answer_and_nothing_is_asked(no_agent, monkeypatch):
    assert (no_agent.api(), no_agent.site(), no_agent.live_site()) == (API_OLD, SITE_OLD, "")
    assert no_agent.spawner.started == 0 and no_agent.agent.asked == []
    for name in API_ENVS:
        monkeypatch.delenv(name)
    assert no_agent.api() == "" == no_agent.site()


def test_the_cache_is_the_deployments_own(world):
    other = _World()
    other.agent.answer = _answer(API_B, SITE_B)
    other.urls.warm_cache()
    assert (world.api(), other.api()) == (API_A, API_B)


def test_the_three_times_are_parameters():
    w = _World()
    w.urls = PublicUrls(cache_s=1.0, max_age_s=2.0, refresh_timeout_s=0.25, fetch=w.agent,
                        clock=w.clock, spawn=w.spawner)
    w.urls.warm_cache()
    w.clock.t += 1.0
    w.agent.answer = None
    assert w.api() == API_A and w.spawner.started == 1
    w.spawner.run()
    assert w.agent.asked[-1][1] == 0.25
    w.clock.t += 1.0
    assert w.api() == API_OLD


# ── an address found by the NAME of its tunnel ───────────────────────────────
def test_the_named_address_is_its_tunnel_and_the_others_do_not_move(world):
    world.agent.answer = _answer(API_A, SITE_A, DOOR_A)
    world.urls.clear_cache()
    world.urls.warm_cache()
    assert (world.door(), world.api(), world.site()) == (DOOR_A, API_A, SITE_A)
    world.agent.answer = _answer(API_B, SITE_B, DOOR_B)                  # a rotation
    world.clock.t += pu.LINK_CACHE_S + 1
    assert world.door() == DOOR_A
    world.spawner.run()
    assert world.door() == DOOR_B


def test_an_answer_without_that_tunnel_falls_back_and_does_not_read_the_variable(world, monkeypatch):
    monkeypatch.setenv("EX_DOOR_URL", DOOR_B)
    assert world.door() == world.api() == API_A


def test_with_no_agent_the_named_address_takes_its_variable_then_the_fallback(no_agent, monkeypatch):
    monkeypatch.setenv("EX_DOOR_URL", DOOR_B)
    assert no_agent.door() == DOOR_B and no_agent.api() == API_OLD
    monkeypatch.delenv("EX_DOOR_URL")
    assert no_agent.door() == API_OLD


def test_the_other_addresses_never_fall_back_to_the_named_one(no_agent, monkeypatch):
    monkeypatch.setenv("EX_DOOR_URL", DOOR_B)
    for name in API_ENVS:
        monkeypatch.delenv(name)
    assert no_agent.api() == "" == no_agent.site()
    assert no_agent.door() == DOOR_B


# ── the shell's door ─────────────────────────────────────────────────────────
def _main(monkeypatch, capsys, *argv, stdin="", urls=None):
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    code = main(list(argv), urls=urls)
    out = capsys.readouterr()
    return code, out.out, out.err


SHARED = json.dumps(_answer(API_A, SITE_A, DOOR_A))


@pytest.mark.parametrize("argv,stdin,expected", [
    (("--pick", SITE_PORT), SHARED, SITE_A),
    (("--pick", API_PORT), SHARED, DOOR_A),
    (("--pick", API_PORT, "--skip", "door"), SHARED, API_A),
    (("--pick", API_PORT, "--skip", "api", "--skip", "door"), SHARED, ""),
    (("--pick-name", "door"), SHARED, DOOR_A),
    (("--pick-name", "absent"), SHARED, ""),
    (("--pick", API_PORT), "", ""),
    (("--pick", API_PORT), "not json", ""),
    (("--pick-name", "door"), "not json", ""),
])
def test_the_command_prints_the_address_or_nothing(monkeypatch, capsys, argv, stdin, expected):
    assert _main(monkeypatch, capsys, *argv, stdin=stdin) == (0, f"{expected}\n", "")


def test_the_command_reads_the_deployment_it_is_given(monkeypatch, capsys):
    w = _World()
    w.agent.answer = _answer(API_A, SITE_A, DOOR_A)
    assert _main(monkeypatch, capsys, "--pick", API_PORT, stdin=SHARED, urls=w.urls)[1] \
        == f"{API_A}\n"
    assert _main(monkeypatch, capsys, "--tunnel", API_PORT, urls=w.urls)[1] == f"{API_A}\n"
    assert _main(monkeypatch, capsys, "--tunnel", API_PORT, "--skip", "api", urls=w.urls)[1] == "\n"
    assert w.urls.skip_tunnels == ("door",)                              # the caller's, untouched


@pytest.mark.parametrize("argv", [(), ("--pick",), ("--pick", "1", "2"), ("--other", "1"),
                                  ("--skip", "door")])
def test_a_command_line_it_does_not_read_is_exit_2(monkeypatch, capsys, argv):
    code, out, err = _main(monkeypatch, capsys, *argv)
    assert (code, out) == (2, "") and err.startswith("usage: ")


def _command(*argv, cwd):
    env = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run([sys.executable, *argv], input=SHARED, capture_output=True, text=True,
                          cwd=cwd, env=env, timeout=60)


def test_the_module_is_a_command(tmp_path):
    """`-W error`: the package root does not import the module, or `-m` would warn of a second copy."""
    done = _command("-W", "error", "-m", "cogno_gateway.public_url", "--pick", API_PORT, "--skip",
                    "door", cwd=tmp_path)
    assert (done.returncode, done.stdout, done.stderr) == (0, f"{API_A}\n", "")
    refused = _command("-m", "cogno_gateway.public_url", cwd=tmp_path)
    assert refused.returncode == 2 and refused.stdout == ""


def test_the_file_runs_with_the_standard_library_alone(tmp_path):
    """By path, isolated (`-I`) and with no site-packages (`-S`): nothing of the package is there."""
    done = _command("-I", "-S", str(ROOT / "cogno_gateway" / "public_url.py"), "--pick-name", "door",
                    cwd=tmp_path)
    assert (done.returncode, done.stdout, done.stderr) == (0, f"{DOOR_A}\n", "")
