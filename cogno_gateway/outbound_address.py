"""
cogno_gateway.outbound_address — where SOMEBODY ELSE may point the server: a public address, and nowhere else.

``ChannelConfig.base_url`` is often typed by a customer, and the SERVER then connects to it. Left
unchecked, ``http://127.0.0.1:…``, or a name that resolves to a private address, makes the server ask
its own neighbours on the caller's behalf (SSRF). :class:`OutboundGuard` is the ONE definition of "is
that destination public", for the moment the value is SAVED and again when it is USED. **On any doubt the
answer is a refusal**: a name that does not resolve, an answer that is empty or that nobody could read, a
check that broke. One option lets a name with no address through, and it is off unless you ask for it
(``allow_unresolved`` of :meth:`OutboundGuard.marked_host_is_internal`).

**What is public.** EVERY address the name resolves to passes ``is_public`` (:func:`address_is_public`:
loopback, private, link-local with the cloud metadata address, shared, reserved and multicast do not),
none of them is an address of THIS machine, and the name is not one this deployment is published on
(``own_urls``). A URL must also be ``http(s)``, with no credentials in it.

**A number has many spellings, and none is read here.** ``0x7f000001``, ``2130706433``, ``127.1`` and
``0177.0.0.1`` may all be 127.0.0.1, and which of them are is the system's decision. So a host is never
judged by how it is written: it is resolved, by the resolver the connection would use, and what is judged
is the address that comes back. An IPv6 address that carries an IPv4 one is judged as that one. The name
looked up is the one the client puts on the connection, byte for byte, down to a trailing dot.

**Who is held to it.** That is the application's rule. An operator who runs a messaging service on the
same machine is a normal deployment, so a stored destination remembers which case it is: one the rule was
applied to carries :data:`PUBLIC_ONLY_KEY`, and that mark is what makes the USE check it again. The mark
is the application's to write: drop it from whatever a caller sends.

**At use.** :meth:`OutboundGuard.guarded_channel_class` checks the address before every call of a marked
channel, so a name that has moved to an internal address since it was saved is refused. The Cloud API's
media download asks the provider for a second URL and goes there, so on a marked channel it runs over
:meth:`OutboundGuard.public_transport`, which refuses a non-public address at the moment of connecting,
whatever name, literal or answer led to it. No client here follows a redirect.

**What each call is promised.**

* Whatever runs over :meth:`OutboundGuard.public_transport`, the Cloud media download of a MARKED channel
  among it: the address being connected to is public.
* The other calls of a marked channel: the address was public when it was asked about, right before the
  call. For the stronger promise, use the transport.
* A channel with NO mark: nothing about its ``base_url``, which is the operator's to answer for. A media
  download is still refused when that address is found public and the second URL is not, and when the
  check could not tell which of the two cases it is.
"""

from __future__ import annotations

import asyncio
import errno
import ipaddress
import logging
import re
import socket
from typing import Any, Awaitable, Callable, Iterable, Mapping, Optional, Sequence
from urllib.parse import urlsplit

import httpcore
import httpx

from cogno_gateway import net
from cogno_gateway.cloud import WhatsAppCloudChannel
from cogno_gateway.evolution import EvolutionChannel
from cogno_gateway.failure import CALL_ERRORS, without_text
from cogno_gateway.ports import GatewayError
from cogno_gateway.types import ChannelConfig, MediaRef, OutboundMessage, SendResult

__all__ = [
    "INTERNAL",
    "INVALID",
    "OutboundGuard",
    "PUBLIC",
    "PUBLIC_ONLY_KEY",
    "REFUSED_ERROR",
    "RESOLVE_TIMEOUT_S",
    "UNRESOLVED",
    "address_fields",
    "address_is_public",
    "note_refused",
    "system_resolver",
]

logger = logging.getLogger(__name__)

#: The mark on a stored destination the public rule was applied to. ``True`` is the mark, nothing else is.
PUBLIC_ONLY_KEY = "public_only"

#: The closed answers of :meth:`OutboundGuard.host_destination` and :meth:`OutboundGuard.url_destination`.
#: Only :data:`PUBLIC` lets a call go out.
PUBLIC = "public"
INTERNAL = "internal"
UNRESOLVED = "unresolved"      # no DNS answer in time: nothing is known about it
INVALID = "invalid"            # not an http(s) URL with a host and no credentials, or not a host

#: How long a name may take to resolve. The name is somebody else's, and so is its DNS server.
RESOLVE_TIMEOUT_S = 5.0

#: ``SendResult.error``, and the text of the exception, of a call the rule stopped.
REFUSED_ERROR = "destination_not_public"

#: ``async (host, port) -> [address, …]``.
Resolver = Callable[[str, int], Awaitable[Sequence[str]]]
#: ``(address) -> bool``: may a call go to this literal address?
AddressRule = Callable[[str], bool]
#: ``(surface, state) -> None``: told of every refusal.
OnRefused = Callable[[str, str], None]

#: The well-known NAT64 prefix (RFC 6052): the address IS the IPv4 one in its last 32 bits. The local-use
#: one (``64:ff9b:1::/48``, RFC 8215) places those bits as its operator likes, so nobody else can read
#: which address it is, and it is not public.
_NAT64 = ipaddress.IPv6Network("64:ff9b::/96")
#: The only IPv6 space handed out for the internet. Outside it, whatever ``is_global`` says of a range
#: with no entry in its tables, are the deprecated site-local (``fec0::/10``), the IPv4-compatible and
#: IPv4-translated spellings of an IPv4 address, and ranges nobody owns.
_GLOBAL_UNICAST = ipaddress.IPv6Network("2000::/3")
#: Not public on ANY Python this package runs on, whose own tables differ by patch release: the protocol
#: assignments (the anycast addresses a router answers on are among them), 6to4 (an IPv4 address inside),
#: and a documentation range.
_NOT_PUBLIC: "tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]" = (
    ipaddress.IPv4Network("192.0.0.0/24"),
    ipaddress.IPv6Network("2001::/23"),
    ipaddress.IPv6Network("2002::/16"),
    ipaddress.IPv6Network("3fff::/20"),
)

#: What a host is written with once it is ASCII and lower case: a name, or an address of either family.
_HOST_NAME = re.compile(r"[a-z0-9_.:-]+")


def _reached(ip: "ipaddress.IPv4Address | ipaddress.IPv6Address"
             ) -> "ipaddress.IPv4Address | ipaddress.IPv6Address":
    """The address a connection to ``ip`` ends at: the IPv4 one inside an IPv4-mapped or NAT64 address."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return ip.ipv4_mapped
        if ip in _NAT64:
            return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip


def address_is_public(address: str) -> bool:
    """Is this literal IP address one on the public internet? ``False`` for anything that is no address."""
    try:
        ip = _reached(ipaddress.ip_address(address))
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip not in _GLOBAL_UNICAST:
        return False
    if any(ip in network for network in _NOT_PUBLIC):
        return False
    return bool(ip.is_global) and not ip.is_multicast


async def system_resolver(host: str, port: int) -> "list[str]":
    """Every address ``host`` resolves to: the lookup the package's own connections make
    (:func:`cogno_gateway.net.resolve_addresses`), without repeats and without an IPv6 zone."""
    found = [str(address).split("%", 1)[0] for _, address in await net.resolve_addresses(host, port)]
    return list(dict.fromkeys(found))


def _is_this_machine(address: str) -> bool:
    """Is ``address``, or the IPv4 one it carries, one of this machine's own? Only a local address can be
    bound, and a machine without that family has none. Any OTHER failure proves nothing, so it is raised."""
    ip = _reached(ipaddress.ip_address(address))
    try:
        with socket.socket(socket.AF_INET6 if ip.version == 6 else socket.AF_INET,
                           socket.SOCK_DGRAM) as probe:
            probe.bind((str(ip), 0))
        return True
    except OSError as exc:
        if exc.errno in (errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT):
            return False
        raise


def _compared(host: str) -> str:
    """The form two host names are COMPARED in, never the one looked up: no brackets, no trailing dot, lower
    case, and ASCII. Raises ``UnicodeError`` for a name the lookup could not encode."""
    name = host.strip().strip("[]")
    if not name.isascii():
        name = name.encode("idna").decode("ascii")
    return name.rstrip(".").lower()


def _looked_up(host: str) -> str:
    """What the resolver is asked for: ``host``, byte for byte. Only a name that is not ASCII is written in
    the encoding the system's lookup gives it, and an IPv6 address loses the brackets a URL puts on it."""
    if host.startswith("[") and host.endswith("]") and ":" in host:
        return host[1:-1]
    return host if host.isascii() else host.encode("idna").decode("ascii")


def _own_names_in(url: Any) -> "set[str]":
    """The names an address of ours goes by, as they are compared. Blank: there is none. Raises when it is no
    text or names no host: a scheme with nothing behind it and a list of addresses do not. One that is not
    ASCII goes by two: as the lookup writes it and as the HTTP client does."""
    if not isinstance(url, str):
        raise ValueError("an address of ours is not a text")
    if not url.strip():
        return set()
    text = url.strip()
    host = urlsplit(text if "://" in text or text.startswith("//") else "//" + text).hostname or ""
    names = {_compared(host)}
    if not host.isascii():
        try:
            names.add(_compared(httpx.URL("https://" + host).raw_host.decode("ascii")))
        except httpx.InvalidURL:        # then no such client can write it, and only the lookup's form is left
            pass
    if names & {"http", "https"} or not all(_HOST_NAME.fullmatch(name) for name in names):
        raise ValueError("an address of ours names no host")
    return names


def address_fields(config: "Mapping[str, Any]") -> "dict[str, Any]":
    """The entries of a stored configuration that name an address: a key ending in ``url`` (``base_url``,
    ``instance_url``) or a text with ``://`` in it under any other name. Blank ones are left out. The name
    is whatever a caller typed, so the rule is not on a list of them."""
    return {k: v for k, v in config.items()
            if (str(k).lower().endswith("url") or (isinstance(v, str) and "://" in v))
            and v is not None and str(v).strip()}


def note_refused(surface: str, state: str) -> None:
    """The one line a refusal leaves: at which door and why, never the address."""
    logger.warning("event=outbound_address_refused surface=%s reason=%s", surface, state)


class OutboundGuard:
    """The public rule of ONE deployment. Build it once and use it at every door.

    ``own_urls`` is REQUIRED: the readers of the addresses this deployment is published on
    (``urls.link_base(…)`` in a lambda), asked on every check because an address moves. A name of ours is
    refused although it resolves to a public address: what answers there is this same server. A reader
    answers ONE address, or ``""`` when there is none. One that raises, or whose answer names no host (a
    bare ``https:``, a list), leaves it unknown which names are ours, and every destination is refused until
    it is mended. Pass ``()`` only if this deployment is published nowhere.

    ``resolver`` and ``is_public`` are the lookup and the rule on one address (:func:`system_resolver`,
    :func:`address_is_public`). What a replacement answers is believed; what it FAILS to answer is a refusal.
    Only ``True`` is public, and one that raises, answers nothing or answers what is no address has not said
    so."""

    def __init__(self, *, own_urls: "Iterable[Callable[[], str]]",
                 resolver: Resolver = system_resolver,
                 is_public: AddressRule = address_is_public,
                 resolve_timeout_s: float = RESOLVE_TIMEOUT_S) -> None:
        self.own_urls = tuple(own_urls)
        self.resolver = resolver
        self.is_public = is_public
        self.resolve_timeout_s = resolve_timeout_s

    # -- the rule --------------------------------------------------------
    def own_names(self) -> "frozenset[str]":
        """The host names this deployment is published on, now, as they are compared. Raises when a reader
        does, or answers something that names no host."""
        names: "set[str]" = set()
        for read in self.own_urls:
            names |= _own_names_in(read())
        return frozenset(names)

    def _verdict(self, address: Any) -> "Optional[bool]":
        """May a call go to this literal address? ``None``: the check could not say, a refusal too."""
        try:
            text = str(address)
            ipaddress.ip_address(text)      # an address as it stands, its zone included, or no verdict
            bare = text.split("%", 1)[0]
            said = self.is_public(bare)
            if said is not True:
                return False if said is False else None
            if ":" in bare and int(ipaddress.IPv6Address(bare)) < 2 ** 32:
                return False                # `::127.0.0.1`: an IPv4 address in an obsolete spelling
            return not _is_this_machine(bare)
        except Exception:  # noqa: BLE001 — a check that broke has not said yes
            return None

    def address_allowed(self, address: Any) -> bool:
        """May a call go to this literal IP address? Never raises."""
        return self._verdict(address) is True

    async def _judge(self, host: str, port: int) -> "tuple[str, bool]":
        """The answer for a host as its client writes it, and whether it was FOUND: a check that could not
        be made answers a refusal, and must not be read as «this is known to be an internal address»."""
        try:
            name, asked = _compared(host), _looked_up(host)
        except UnicodeError:
            return UNRESOLVED, False
        if not name or asked != asked.strip().strip("[]"):
            return INVALID, True            # nothing is looked up that a client may still tidy into another name
        try:
            if name in self.own_names():
                return INTERNAL, True
        except Exception:  # noqa: BLE001 — which names are ours is not known, so it may be one
            return INTERNAL, False
        try:
            # The answer is read INSIDE the `try`: one that is lazy is empty, or breaks, only when it is read.
            addresses = list(await asyncio.wait_for(self.resolver(asked, port), self.resolve_timeout_s))
        except Exception:  # noqa: BLE001 — a lookup that failed, in whatever way, is no answer
            return UNRESOLVED, False
        if not addresses:
            return UNRESOLVED, False
        verdicts = [self._verdict(address) for address in addresses]
        if all(verdict is True for verdict in verdicts):
            return PUBLIC, True
        return INTERNAL, None not in verdicts

    async def _judge_url(self, url: Any) -> "tuple[str, bool]":
        """:meth:`_judge` of an ``http(s)`` URL. It is read by the HTTP client's own parser and the host is
        taken as that client WRITES it on the connection, so what is checked is what is connected to."""
        if not isinstance(url, str):
            return INVALID, True
        try:
            parsed = httpx.URL(url)
            host = parsed.raw_host.decode("ascii")
            # `parsed.host` raises for a name the client cannot read, and that client could not be sent there.
            if parsed.scheme not in ("http", "https") or parsed.userinfo or not parsed.host:
                return INVALID, True
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
        except Exception:  # noqa: BLE001 — a URL the client cannot read is not one it can be sent to
            return INVALID, True
        return await self._judge(host, port)

    async def host_destination(self, host: Any, port: int = 443) -> str:
        """:data:`PUBLIC` when EVERY address of ``host`` is one a call may go to, :data:`INTERNAL` when any is
        not or the check could not be made, :data:`UNRESOLVED` when the name gave none, :data:`INVALID` when
        there is no name, or one with a space around it or in brackets that hold no IPv6 address. Give the
        host exactly as the client will be given it: it is looked up as written. Never raises."""
        return (await self._judge(host, port))[0] if isinstance(host, str) else INVALID

    async def url_destination(self, url: Any) -> str:
        """:meth:`host_destination` of an ``http(s)`` URL; :data:`INVALID` for anything else. Never raises."""
        return (await self._judge_url(url))[0]

    async def marked_host_is_internal(self, stored: Any, *, port: int,
                                      allow_unresolved: bool = False) -> bool:
        """At USE, for a destination that is no channel (a mail server): must the connection to the ``host``
        of ``stored``, saved under the public rule, NOT be made? ``True`` for every answer but
        :data:`PUBLIC`: an internal address, no host at all, a check that broke, and a name that gave no
        address, about which nothing is known. A block with no mark is not asked about.

        ``allow_unresolved=True``, and only ``True``, leaves that last case, and no other, to the client,
        which reports the name that does not resolve. The rule says nothing about a connection made that way."""
        if not isinstance(stored, Mapping) or stored.get(PUBLIC_ONLY_KEY) is not True:
            return False
        state = await self.host_destination(stored.get("host"), port)
        return state != PUBLIC and not (allow_unresolved is True and state == UNRESOLVED)

    # -- the connection --------------------------------------------------
    async def open_public(self, address: str, port: int, timeout: "Optional[float]" = None,
                          local_address: "Optional[str]" = None, socket_options: Any = None
                          ) -> httpcore.AsyncNetworkStream:
        """Open one TCP connection, to a public address only. ``address`` is the literal IP about to be
        connected to, so there is no second lookup between this check and the connection."""
        if not self.address_allowed(address):
            raise httpcore.ConnectError(REFUSED_ERROR)
        return await net._open_tcp(address, port, timeout=timeout, local_address=local_address,
                                   socket_options=socket_options)

    def public_transport(self) -> net.FamilyFallbackTransport:
        """The package's own HTTP transport, connecting through :meth:`open_public`. It raises when the
        installed HTTP library offers no place for the check: a call without it is not made."""
        transport = net.FamilyFallbackTransport(backend=net.FamilyFallbackBackend(
            family=net.ip_family(), connect_timeout=net.connect_timeout(), opener=self.open_public))
        if transport.backend is None:
            raise GatewayError(REFUSED_ERROR)
        return transport

    # -- the channel -----------------------------------------------------
    def guarded_channel_class(self, cls: Any, *, public_only: bool,
                              on_refused: OnRefused = note_refused) -> Any:
        """``cls`` (a WhatsApp adapter) with its ``base_url`` held to the public rule at every call. For an
        adapter whose ``base_url`` somebody typed: with a blank one there is no address to approve.

        ``public_only`` is the mark of the stored row. Without it nothing is refused for being internal: the
        only thing held is a Cloud media download whose ``base_url`` is not KNOWN to be internal, because the
        address it goes to is the answer of whoever that server is. ``on_refused`` is told ``(surface,
        state)`` of each refusal; it cannot turn one into a call."""
        if issubclass(cls, WhatsAppCloudChannel):
            return _named_as(_guarded_cloud(self, cls, public_only, on_refused), cls)
        if issubclass(cls, EvolutionChannel):
            return _named_as(_guarded_evolution(self, cls, public_only, on_refused), cls)
        raise GatewayError(f"no guard for {cls.__name__}: its outbound calls are not known here")


def _named_as(guarded: Any, cls: Any) -> Any:
    """The guarded adapter keeps the name of the one it is: whoever reads the class of a channel reads
    which provider it speaks to."""
    guarded.__name__, guarded.__qualname__ = cls.__name__, cls.__qualname__
    return guarded


def _tell(on_refused: OnRefused, surface: str, state: str) -> None:
    try:
        on_refused(surface, state)
    except Exception:  # noqa: BLE001 — the refusal stands whatever becomes of its record
        note_refused(surface, state)


def _guarded(guard: OutboundGuard, cls: Any, public_only: bool, on_refused: OnRefused) -> Any:
    class Guarded(cls):
        def __init__(self, config: ChannelConfig) -> None:
            super().__init__(config)
            self._guard_config = config

        async def _guard_refuses(self) -> bool:
            if not public_only:
                return False
            state = await guard.url_destination(self._guard_config.base_url)
            if state == PUBLIC:
                return False
            _tell(on_refused, "channel_use", state)
            return True

        async def send(self, recipient: str, message: OutboundMessage) -> SendResult:
            if await self._guard_refuses():
                return SendResult(ok=False, error=REFUSED_ERROR)
            return await super().send(recipient, message)

        async def send_typing(self, recipient: str, *, recording: bool = False) -> bool:
            if await self._guard_refuses():
                return False
            return await super().send_typing(recipient, recording=recording)

        async def fetch_media(self, ref: MediaRef) -> bytes:
            if await self._guard_refuses():
                raise GatewayError(REFUSED_ERROR)
            return await super().fetch_media(ref)
    return Guarded


def _guarded_evolution(guard: OutboundGuard, cls: Any, public_only: bool,
                       on_refused: OnRefused) -> Any:
    class GuardedEvolution(_guarded(guard, cls, public_only, on_refused)):  # type: ignore[misc]
        async def group_info(self, group_jid: str, *, timeout: float = 3.0) -> Any:
            if await self._guard_refuses():
                return (), (), ""                # the adapter's own "could not be read"
            return await super().group_info(group_jid, timeout=timeout)
    return GuardedEvolution


def _guarded_cloud(guard: OutboundGuard, cls: Any, public_only: bool, on_refused: OnRefused) -> Any:
    class GuardedCloud(_guarded(guard, cls, public_only, on_refused)):  # type: ignore[misc]
        async def fetch_media(self, ref: MediaRef) -> bytes:
            cfg = self._guard_config
            state, found = await guard._judge_url(cfg.base_url)
            if state == INTERNAL and found and not public_only:
                return await super().fetch_media(ref)       # the operator's own address
            if state != PUBLIC:
                _tell(on_refused, "channel_use", state)
                raise GatewayError(REFUSED_ERROR)
            auth = {"Authorization": f"Bearer {cfg.token}"}
            try:
                async with net.build_async_client(cfg, transport=guard.public_transport(),
                                                  trust_env=False) as client:
                    meta = await client.get(f"{cfg.base_url.rstrip('/')}/{ref.ref}", headers=auth)
                    meta.raise_for_status()
                    url = meta.json().get("url", "")
                    where = await guard.url_destination(url)
                    if where != PUBLIC:
                        _tell(on_refused, "channel_media", where)
                        raise GatewayError(REFUSED_ERROR)
                    download = await client.get(url, headers=auth)
                    download.raise_for_status()
                    return download.content
            except CALL_ERRORS as exc:
                raise without_text(exc) from None
    return GuardedCloud
