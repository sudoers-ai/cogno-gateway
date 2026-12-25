"""
cogno_gateway.public_url — the address providers deliver to: which one it is, and does it answer.

A webhook is a promise that an address answers. A deployment tells every provider where to deliver
(``ChannelConfig`` for the reply, :mod:`cogno_gateway.provisioning` and
:mod:`cogno_gateway.telegram_provisioning` for the way in), and when that address goes away nothing
reports it: the process is up, its own health check on loopback answers, and the provider retries, and
later drops, messages nobody here ever sees. Two questions about it are answered here.

**Does the address we ADVERTISE answer?** :func:`probe_url`, from inside, in THREE states: ``True``,
``False``, and ``None`` for "there is no advertised address to ask" (a development box). ``None`` is
not a failure and must never be reported as one.

**Which address is it NOW?** A box reached through a tunnel (`ngrok <https://ngrok.com>`_) changes
address when the tunnel restarts, and a variable read at boot then names a dead one. The tunnel's
agent answers on loopback which addresses it serves; :func:`pick_tunnel` and :func:`pick_named_tunnel`
are the rule for "which of them is ours", and :class:`PublicUrls` asks it, falling back to the
variables when there is no agent (a real domain, a container). Which ports, which variables and which
tunnel names are the CALLER's: every one of them is a parameter, and none is assumed here.

**The readers that run per message never wait for the network.** A link put in a message is built
from the address of that moment, inside the event loop, so :meth:`PublicUrls.link_base` returns what a
cache holds and, when that is older than ``cache_s``, starts ONE background refresh (a daemon thread,
one in flight per agent) and returns at once. A hung agent then delays only how fresh a link is.

* A refresh that FAILS (no answer, or an answer that is no JSON object) keeps the last GOOD answer
  until that is ``max_age_s`` old; past it the readers take the variables.
* An answer that IS an object replaces it, whatever it holds: "no tunnel on this port" is believed.
* A quiet process keeps its last good answer however old: the next read serves it once and refreshes.
* Nothing is cached before the first refresh, so an application warms the cache once while it starts,
  where blocking is fine (:meth:`PublicUrls.warm_cache`), and before a periodic pass that WRITES the
  address into a provider (off the loop).

**From a shell.** ``python -m cogno_gateway.public_url`` gives a start-up script the same rule
(:func:`main`). For that this file imports the standard library alone, and the package root does not
import it.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import threading
import time
from typing import Any, Callable, Iterable, Mapping, Optional

__all__ = [
    "HEALTH_PATH",
    "LINK_CACHE_S",
    "LINK_MAX_AGE_S",
    "LINK_TIMEOUT_S",
    "NGROK_API_DEFAULT",
    "NGROK_API_ENV",
    "NGROK_API_OFF",
    "PROBE_TIMEOUT_S",
    "PublicUrls",
    "advertised_url",
    "fetch_tunnels",
    "main",
    "pick_named_tunnel",
    "pick_tunnel",
    "probe_url",
    "start_daemon",
]

logger = logging.getLogger(__name__)

#: The path :func:`probe_url` asks for. The same default the WhatsApp provisioner proves its
#: ``webhook_base`` with, so the two halves of "is our address alive" cannot disagree.
HEALTH_PATH = "/health"

#: Short on purpose: an address that takes longer than this to answer its own health check is already
#: failing the providers, who wait less.
PROBE_TIMEOUT_S = 10.0

#: The variable that says where the tunnel agent's local API is, and where ngrok puts it by default.
NGROK_API_ENV = "NGROK_API"
NGROK_API_DEFAULT = "http://localhost:4040/api"
#: The value that says this process has NO agent: nothing is asked, not even loopback. For a box on a
#: real domain, and for a test run that refuses every connection.
NGROK_API_OFF = "off"

#: Seconds after which a reader starts a background refresh (it still answers with the cache).
LINK_CACHE_S = 5.0
#: Seconds the last GOOD answer is still used once a refresh has failed; past it, the variables.
LINK_MAX_AGE_S = 60.0
#: The timeout of a background refresh. Loopback answers in milliseconds.
LINK_TIMEOUT_S = 1.0

#: The shape an answer must have before ANY caller uses it: ``https://`` and a bare host (an optional
#: port), nothing after. Anything else (a path, a space, another scheme) is no tunnel.
_TUNNEL_URL = re.compile(r"https://[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?(?::[0-9]{1,5})?")


# ── the advertised address ───────────────────────────────────────────────────
def advertised_url(names: "Iterable[str]", env: "Optional[Mapping[str, str]]" = None) -> str:
    """The address the environment advertises: the first of ``names`` that is not blank, with no
    trailing slash, or ``""``. Name the variables in the order the providers were told from, or the
    address probed is one nobody delivers to."""
    source = env if env is not None else os.environ
    for name in names:
        value = str(source.get(name, "") or "").strip().rstrip("/")
        if value:
            return value
    return ""


async def probe_url(url: str, *, client_factory: "Optional[Any]" = None,
                    timeout: float = PROBE_TIMEOUT_S,
                    health_path: str = HEALTH_PATH) -> "Optional[bool]":
    """Does ``url`` answer its own health check? ``True`` it does, ``False`` it does not, ``None``
    **there was nothing to ask** (a blank ``url``), which is not a failure.

    ``client_factory`` (``(timeout=…) -> async context manager``) is where a test answers without a
    socket; the default is :func:`cogno_gateway.net.build_async_client`, whose connect budget and
    address-family walk are the ones every other call of this package has. Never raises."""
    base = str(url or "").strip().rstrip("/")
    if not base:
        return None
    factory = client_factory
    if factory is None:
        from cogno_gateway.net import build_async_client
        factory = build_async_client
    try:
        async with factory(timeout=timeout) as client:
            resp = await client.request("GET", f"{base}{health_path}")
        return int(getattr(resp, "status_code", 500)) < 300
    except Exception as exc:  # noqa: BLE001 — a probe reports, it never raises
        # WARNING and not an alarm: one failed probe is a fact, not yet a verdict (a restart is
        # seconds of 502). Whoever raises the alarm counts how many failed in a row.
        logger.warning("event=public_url_unreachable url=%s error=%s", base, type(exc).__name__)
        return False


# ── which tunnel is ours ─────────────────────────────────────────────────────
def _tunnels(tunnels_json: Any) -> Any:
    return (tunnels_json or {}).get("tunnels", []) if isinstance(tunnels_json, dict) else []


def pick_tunnel(tunnels_json: Any, port: "str | int", *, skip: "Iterable[str]" = ()) -> str:
    """The ``public_url`` of the first ``https`` tunnel whose ``config.addr`` contains ``port``, or
    ``""``. Pure, and tolerant of any shape (an unreadable answer is "no tunnel").

    ``skip`` is the names of the tunnels that are NOT this one although they forward to the same port.
    Without it a second tunnel on the port could become the address the webhooks are registered on;
    such a tunnel is reached by its name, through :func:`pick_named_tunnel`."""
    skipped = frozenset(skip)
    try:
        for t in _tunnels(tunnels_json):
            if (t.get("name") not in skipped
                    and str(port) in str((t.get("config") or {}).get("addr", ""))
                    and t.get("proto") == "https"):
                return str(t.get("public_url", "") or "").rstrip("/")
    except Exception:  # noqa: BLE001 — a malformed answer is no tunnel, never an error
        return ""
    return ""


def pick_named_tunnel(tunnels_json: Any, name: str) -> str:
    """The ``public_url`` of the first ``https`` tunnel called ``name``, or ``""``. For an address
    that shares its port with another. Pure, and tolerant of any shape."""
    try:
        for t in _tunnels(tunnels_json):
            if t.get("name") == name and t.get("proto") == "https":
                return str(t.get("public_url", "") or "").rstrip("/")
    except Exception:  # noqa: BLE001 — a malformed answer is no tunnel, never an error
        return ""
    return ""


def fetch_tunnels(base: str, timeout: float) -> Any:
    """ONE ask of the agent's ``/tunnels``, a BLOCKING call. ``None`` when there is no answer, or no
    agent to ask (``base`` is ``""``). Never raises."""
    if not base:
        return None
    import urllib.request
    try:
        with urllib.request.urlopen(f"{base}/tunnels", timeout=timeout) as r:  # nosec B310 - the agent's own API
            return json.load(r)
    except Exception:  # noqa: BLE001 — no agent is an answer: the caller falls back
        return None


def start_daemon(fn: "Callable[[], None]") -> None:
    """Run ``fn`` on a daemon thread: how a background refresh is started by default."""
    threading.Thread(target=fn, name="public-url-refresh", daemon=True).start()


class PublicUrls:
    """The addresses of ONE deployment, asked of its tunnel agent, with the cache its links are built
    on. Build one per process and keep it: the cache is the object's.

    ``skip_tunnels`` are the names never chosen by port (:func:`pick_tunnel`). ``agent_api`` is where
    the agent answers when the variable ``agent_api_env`` does not say; the value :data:`NGROK_API_OFF`
    in either means there is no agent. ``cache_s``, ``max_age_s`` and ``refresh_timeout_s`` are the
    cache's three times (see the module). ``fetch``, ``clock`` and ``spawn`` are its seams: who asks
    the agent, what time it is, and how a refresh is started."""

    def __init__(self, *, skip_tunnels: "Iterable[str]" = (),
                 agent_api: str = NGROK_API_DEFAULT, agent_api_env: str = NGROK_API_ENV,
                 cache_s: float = LINK_CACHE_S, max_age_s: float = LINK_MAX_AGE_S,
                 refresh_timeout_s: float = LINK_TIMEOUT_S,
                 fetch: "Callable[[str, float], Any]" = fetch_tunnels,
                 clock: "Callable[[], float]" = time.monotonic,
                 spawn: "Callable[[Callable[[], None]], None]" = start_daemon) -> None:
        self.skip_tunnels = tuple(skip_tunnels)
        self.agent_api = agent_api
        self.agent_api_env = agent_api_env
        self.cache_s = cache_s
        self.max_age_s = max_age_s
        self.refresh_timeout_s = refresh_timeout_s
        self.fetch = fetch
        self.clock = clock
        self.spawn = spawn
        #: agent → ``(checked_at, good_at, answer)``: when a refresh last finished, when one last got
        #: an answer, and that answer. Replaced whole, under the lock.
        self._cache: "dict[str, tuple[float, float, Any]]" = {}
        #: The agents with a refresh in flight, at most one per agent.
        self._in_flight: "set[str]" = set()
        self._lock = threading.Lock()

    # -- the agent -------------------------------------------------------
    def agent_base(self, api: str = "", env: "Optional[Mapping[str, str]]" = None) -> str:
        """Where the agent answers: ``api``, else the variable in ``env``, else the variable of the
        PROCESS (a caller that describes a deployment by an explicit ``env`` still never reaches an
        agent the process was told is elsewhere), else ``agent_api``. ``""`` when that is
        :data:`NGROK_API_OFF`: no agent is asked at all."""
        source = env if env is not None else os.environ
        base = (api or str(source.get(self.agent_api_env, "") or "")
                or os.environ.get(self.agent_api_env, "") or self.agent_api).strip().rstrip("/")
        return "" if base.lower() == NGROK_API_OFF else base

    # -- the cache -------------------------------------------------------
    def clear_cache(self) -> None:
        """Forget every cached answer (a test's reset; never needed in production)."""
        with self._lock:
            self._cache.clear()
            self._in_flight.clear()

    def _refresh(self, base: str, timeout: float) -> None:
        """Ask the agent once and swap the cache entry. A failed ask keeps the last good answer (its
        ``good_at`` unchanged, so it ages out). Never raises."""
        try:
            data = self.fetch(base, timeout)
            with self._lock:
                now = self.clock()
                prev = self._cache.get(base)
                if isinstance(data, dict):
                    self._cache[base] = (now, now, data)
                elif prev is not None:
                    self._cache[base] = (now, prev[1], prev[2])
                else:
                    self._cache[base] = (now, float("-inf"), None)
        except Exception:  # noqa: BLE001 — a refresh that fails is a stale cache, never an error
            pass

    def _refresh_in_flight(self, base: str, timeout: float) -> None:
        """The refresh a reader starts: :meth:`_refresh`, then the in-flight mark freed."""
        try:
            self._refresh(base, timeout)
        finally:
            with self._lock:
                self._in_flight.discard(base)

    def cached_answer(self, base: str, *, max_age: float, timeout: float) -> Any:
        """The agent's answer as the cache holds it NOW, or ``None``: never a network call. A cache
        older than ``max_age`` (or none) starts ONE background refresh. Never raises."""
        if not base:
            return None
        start = False
        with self._lock:
            now = self.clock()
            entry = self._cache.get(base)
            if (entry is None or now - entry[0] >= max_age) and base not in self._in_flight:
                self._in_flight.add(base)
                start = True
            answer = None
            if entry is not None:
                checked_at, good_at, data = entry
                # the last refresh got an answer → it is the answer; one failed → only while young
                if checked_at == good_at or now - good_at < self.max_age_s:
                    answer = data
        if start:
            try:
                self.spawn(lambda: self._refresh_in_flight(base, timeout))
            except Exception:  # noqa: BLE001 — no thread → no refresh this time, never an error
                with self._lock:
                    self._in_flight.discard(base)
        return answer

    def warm_cache(self, timeout: float = 3.0) -> None:
        """Refresh the cache NOW: a BLOCKING call, for the start of the process and for a periodic pass
        that writes the address, which runs it off the loop (``asyncio.to_thread``). A no-op with no
        agent, and when a refresh already landed within ``cache_s``. Never raises."""
        base = self.agent_base()
        if not base:
            return
        with self._lock:
            entry = self._cache.get(base)
            if entry is not None and self.clock() - entry[0] < self.cache_s:
                return
        self._refresh(base, timeout)

    # -- an address found by its port ------------------------------------
    def live_url(self, port: "str | int", *, api: str = "",
                 env: "Optional[Mapping[str, str]]" = None, timeout: float = 3.0,
                 max_age: float = 0.0, skip: "Iterable[str]" = ()) -> str:
        """The live public URL of the tunnel on ``port``, or ``""`` when the agent does not answer, has
        none, or answers a URL of any shape but ``https://<host>``. ``skip`` is passed over beside
        ``skip_tunnels``. Never raises.

        ``max_age`` 0 (a sweep, a script): ONE blocking ask, now. ``max_age`` > 0 (a reader that runs
        per message): NO network call, the cache as it stands (:meth:`cached_answer`)."""
        base = self.agent_base(api, env)
        answer = (self.cached_answer(base, max_age=max_age, timeout=timeout) if max_age > 0
                  else self.fetch(base, timeout))
        url = pick_tunnel(answer, port, skip=(*self.skip_tunnels, *skip))
        return url if _TUNNEL_URL.fullmatch(url) else ""

    def resolved_url(self, port: "str | int", url_envs: "Iterable[str]", *,
                     env: "Optional[Mapping[str, str]]" = None, timeout: float = 3.0,
                     max_age: float = 0.0) -> "tuple[str, str]":
        """``(url, source)``: the LIVE tunnel of ``port`` when the agent answers (``"ngrok"``), else
        the address ``url_envs`` advertise (``"env"``), else ``("", "none")``. A caller about to WRITE
        the address into a provider still proves it with :func:`probe_url` first."""
        live = self.live_url(port, env=env, timeout=timeout, max_age=max_age)
        if live:
            return live, "ngrok"
        advertised = advertised_url(url_envs, env)
        return (advertised, "env") if advertised else ("", "none")

    # -- the readers that run per message --------------------------------
    def link_base(self, port: "str | int", url_envs: "Iterable[str]") -> str:
        """The base a LINK is built on, now: :meth:`resolved_url` over the cache, or ``""``. Never a
        network call, never blocks, never raises."""
        return self.resolved_url(port, url_envs, timeout=self.refresh_timeout_s,
                                 max_age=self.cache_s)[0]

    def live_link_base(self, port: "str | int") -> str:
        """The LIVE tunnel of ``port`` over the cache, or ``""``. Never the variables: for an address
        that is told to a person as a fact, where the address of a tunnel that may be gone is worse
        than saying nothing."""
        return self.live_url(port, timeout=self.refresh_timeout_s, max_age=self.cache_s)

    def named_link_base(self, name: str, url_envs: "Iterable[str]", *,
                        fallback: "Callable[[], str]") -> str:
        """The base of a link on an address found by the NAME of its tunnel, because it shares its port
        with another (list that name in ``skip_tunnels``). Over the cache, like :meth:`link_base`:

        * the agent answered and has that tunnel → its URL;
        * it answered WITHOUT that tunnel → ``fallback()``;
        * it did not answer (or there is none) → the address ``url_envs`` advertise, else
          ``fallback()``."""
        answer = self.cached_answer(self.agent_base(), max_age=self.cache_s,
                                    timeout=self.refresh_timeout_s)
        if answer is not None:
            named = pick_named_tunnel(answer, name)
            return named if _TUNNEL_URL.fullmatch(named) else fallback()
        return advertised_url(url_envs) or fallback()


# ── the shell's door ─────────────────────────────────────────────────────────
_USAGE = ("usage: python -m cogno_gateway.public_url "
          "(--pick PORT | --pick-name NAME | --tunnel PORT) [--skip NAME ...]")


def _stdin_json() -> Any:
    try:
        return json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return {}


def main(argv: "Optional[list[str]]" = None, *, urls: "Optional[PublicUrls]" = None) -> int:
    """The same rule for a start-up script. Prints one line, the address or nothing:

    * ``--pick PORT``: read the agent's ``/tunnels`` JSON on stdin and print the URL of the tunnel on
      that port (:func:`pick_tunnel`);
    * ``--pick-name NAME``: the same, by the tunnel's name (:func:`pick_named_tunnel`);
    * ``--tunnel PORT``: ask the agent directly (:meth:`PublicUrls.live_url`).

    ``--skip NAME`` (repeatable, last) is a tunnel never chosen by port. ``urls`` is the deployment an
    application's own script describes; its ``skip_tunnels`` hold here too.

    Exit 0 whether or not there is a tunnel, so any other code means the command itself failed, and 2
    for a command line it does not read."""
    args = list(sys.argv[1:] if argv is None else argv)
    deployment = urls if urls is not None else PublicUrls()
    skip: "list[str]" = []
    while len(args) >= 4 and args[-2] == "--skip":
        skip.append(args.pop())
        args.pop()
    if len(args) == 2 and args[0] == "--pick":
        print(pick_tunnel(_stdin_json(), args[1], skip=(*deployment.skip_tunnels, *skip)))
        return 0
    if len(args) == 2 and args[0] == "--pick-name":
        print(pick_named_tunnel(_stdin_json(), args[1]))
        return 0
    if len(args) == 2 and args[0] == "--tunnel":
        print(deployment.live_url(args[1], skip=skip))
        return 0
    print(_USAGE, file=sys.stderr)
    return 2


if __name__ == "__main__":  # pragma: no cover — the command line, run in a subprocess by the tests
    raise SystemExit(main())
