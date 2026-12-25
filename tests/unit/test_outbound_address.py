"""Where somebody else may point the server: `cogno_gateway.outbound_address`.

The rule on one address, the many spellings of an internal one, the name that moves after it was
approved, and the adapters held to it at every call. A refusal is the answer on any doubt.

No test opens a connection or asks a DNS server: names answer from a table, a number written as a host
is read by the system with `AI_NUMERICHOST` (which never asks a server), and the wire is
`httpx.MockTransport` or an opener that records the address it was asked for."""

from __future__ import annotations

import errno
import inspect
import ipaddress
import json
import logging
import socket
from types import MappingProxyType

import httpcore
import httpx
import pytest

from cogno_gateway import (ChannelConfig, EvolutionChannel, GatewayError, MediaRef, OutboundMessage,
                           TelegramChannel, WhatsAppCloudChannel, cloud, evolution, net)
from cogno_gateway import outbound_address as oa
from cogno_gateway.outbound_address import (INTERNAL, INVALID, PUBLIC, PUBLIC_ONLY_KEY, REFUSED_ERROR,
                                            UNRESOLVED, OutboundGuard, address_fields,
                                            address_is_public, system_resolver)

LOGGER = "cogno_gateway.outbound_address"
PUBLIC_V4, OTHER_V4, PUBLIC_V6 = "1.1.1.1", "8.8.8.8", "2606:4700:4700::1111"

#: name → what the DNS answers. Nothing else resolves.
DNS = {
    "evo.example.com": [PUBLIC_V4],
    "cdn.example.com": [OTHER_V4],
    "both.example.com": [PUBLIC_V4, PUBLIC_V6],
    "inside.example.com": ["10.1.2.3"],
    "mixed.example.com": [PUBLIC_V4, "127.0.0.1"],
    "meta.example.com": ["169.254.169.254"],
    "panel.example.com": [PUBLIC_V4],
    "localhost": ["127.0.0.1"],
    "chat-server": ["172.18.0.5"],                      # a container's name
    # ASCII names of a host that is typed in Unicode
    "fass.example.com": [PUBLIC_V4],
    "xn--fa-hia.example.com": ["127.0.0.1"],
    # a name with the final dot is another question, and may have another answer
    "evo.example.com.": [PUBLIC_V4],
    "localhost.": ["127.0.0.1"],
    "dotted.example.com": [PUBLIC_V4],
    "dotted.example.com.": ["10.1.2.3"],
    "xn--dott-epa.example.com": [PUBLIC_V4],
    "xn--dott-epa.example.com.": ["10.1.2.3"],
}


class _Dns:
    def __init__(self):
        self.table, self.asked = dict(DNS), []

    async def __call__(self, host, port):
        self.asked.append((host, port))
        if host.lower() in self.table:              # a DNS does not read the case, but is asked as given
            return self.table[host.lower()]
        found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, flags=socket.AI_NUMERICHOST)
        return [info[4][0] for info in found]


@pytest.fixture
def dns():
    return _Dns()


@pytest.fixture
def guard(dns):
    return OutboundGuard(own_urls=(lambda: "https://panel.example.com/login",), resolver=dns)


# ── one literal address ──────────────────────────────────────────────────────
NOT_PUBLIC = [
    "127.0.0.1", "127.255.255.254", "0.0.0.0", "0.1.2.3", "10.0.0.1", "172.16.0.1", "172.31.255.255",
    "192.168.1.1", "169.254.169.254", "100.64.0.1", "192.0.0.1", "192.0.0.9", "192.0.0.170", "192.0.2.1",
    "198.18.0.1", "198.51.100.1", "203.0.113.1", "224.0.0.1", "224.0.1.1", "239.255.255.255",
    "240.0.0.1", "255.255.255.255",
    "::", "::1", "::2", "fe80::1", "febf::1", "fc00::1", "fd00:ec2::254", "fec0::1", "ff02::1", "ff0e::1",
    "100::1", "2001:db8::1", "3fff::1", "4000::1", "5f00::1", "2001::1", "2001:1::1", "2001:20::1",
    # an IPv4 address inside: mapped, compatible, translated, NAT64, 6to4
    "::ffff:127.0.0.1", "::ffff:7f00:1", "::ffff:10.0.0.1", "::ffff:169.254.169.254", "::127.0.0.1",
    "::7f00:1", "::1.1.1.1", "::ffff:0:127.0.0.1", "::ffff:0:1.1.1.1", "64:ff9b::7f00:1",
    "64:ff9b::a00:1", "64:ff9b::a9fe:a9fe", "64:ff9b:1::7f00:1", "64:ff9b:1::101:101", "2002:7f00:1::",
    "2002:101:101::", "2001:0:7f00:1::",
    # not an address, so not a public one
    "", " ", "localhost", "evo.example.com", "1.1.1", "0x7f.0.0.1", "0177.0.0.1", "2130706433",
    "1.1.1.1 ", "1.1.1.1/32", "[::1]", "1.1.1.256",
]


@pytest.mark.parametrize("address", NOT_PUBLIC)
def test_an_address_that_is_not_public(guard, address):
    assert address_is_public(address) is False
    assert guard.address_allowed(address) is False


@pytest.mark.parametrize("address", [PUBLIC_V4, OTHER_V4, PUBLIC_V6, "172.15.0.1", "172.32.0.1",
                                     "192.167.1.1", "100.63.0.1", "::ffff:1.1.1.1", "64:ff9b::101:101"])
def test_an_address_that_is(guard, address):
    assert address_is_public(address) is True
    assert guard.address_allowed(address) is True


def test_an_address_is_public_the_same_in_every_spelling_ipaddress_gives_it():
    for address in NOT_PUBLIC:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            continue
        assert not address_is_public(ip.exploded) and not address_is_public(ip.compressed.upper())


def test_a_zone_does_not_hide_the_address(guard):
    assert guard.address_allowed("fe80::1%eth0") is False
    assert guard.address_allowed("::1%lo") is False
    assert guard.address_allowed(f"{PUBLIC_V6}%eth0") is True
    for broken in (f"{PUBLIC_V4}%eth0", f"{PUBLIC_V6}%", f"{PUBLIC_V6}%a%b"):
        assert guard.address_allowed(broken) is False                    # no address: a name with a `%` in it


async def test_an_address_that_cannot_be_read_never_raises():
    class Unreadable:
        def __str__(self):
            raise RuntimeError("words")

    async def resolver(host, port):
        return [PUBLIC_V4, Unreadable()]
    guard = OutboundGuard(own_urls=(), resolver=resolver)
    assert guard.address_allowed(Unreadable()) is False
    assert await guard.host_destination("evo.example.com") == INTERNAL


def test_an_address_of_this_machine_is_refused_whatever_the_rule_says(dns):
    guard = OutboundGuard(own_urls=(), resolver=dns, is_public=lambda address: True)
    assert guard.address_allowed("127.0.0.1") is False
    assert guard.address_allowed("::ffff:127.0.0.1") is False
    assert guard.address_allowed("64:ff9b::7f00:1") is False
    assert guard.address_allowed("::127.0.0.1") is False                 # the obsolete spelling
    assert guard.address_allowed("not an address") is False
    assert guard.address_allowed(PUBLIC_V4) is True                      # the control


@pytest.mark.parametrize("code,ours", [(errno.EADDRNOTAVAIL, False), (errno.EAFNOSUPPORT, False),
                                       (errno.EMFILE, True), (errno.EPERM, True), (None, True)])
def test_a_machine_that_cannot_say_whether_an_address_is_its_own_refuses_it(monkeypatch, guard, code,
                                                                            ours):
    def no_socket(*args):
        raise OSError(code, "words")
    monkeypatch.setattr(oa.socket, "socket", no_socket)
    assert guard.address_allowed(PUBLIC_V4) is not ours


@pytest.mark.parametrize("verdict", [1, "yes", None, 0])
def test_only_true_is_public(dns, verdict):
    guard = OutboundGuard(own_urls=(), resolver=dns, is_public=lambda address: verdict)
    assert guard.address_allowed(PUBLIC_V4) is False


async def test_a_rule_that_breaks_has_not_said_yes(dns):
    def broken(address):
        raise RuntimeError("words")
    guard = OutboundGuard(own_urls=(), resolver=dns, is_public=broken)
    assert await guard.host_destination("evo.example.com") == INTERNAL


# ── a host ───────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("host,expected", [
    ("evo.example.com", PUBLIC), ("EVO.Example.COM", PUBLIC), ("evo.example.com.", PUBLIC),
    (" evo.example.com ", INVALID), ("both.example.com", PUBLIC), (PUBLIC_V4, PUBLIC),
    (PUBLIC_V6, PUBLIC), (f"[{PUBLIC_V6}]", PUBLIC),
    ("inside.example.com", INTERNAL), ("mixed.example.com", INTERNAL), ("meta.example.com", INTERNAL),
    ("chat-server", INTERNAL), ("localhost", INTERNAL), ("LOCALHOST.", INTERNAL),
    ("panel.example.com", INTERNAL), ("Panel.Example.com.", INTERNAL),   # ours, on a public address
    ("unknown.example.com", UNRESOLVED), ("a" * 64 + ".example.com", UNRESOLVED),
    ("\u00e9" * 80, UNRESOLVED), (".\u00e9", UNRESOLVED), ("evo.example.com\0", UNRESOLVED),
    ("[evo.example.com]", INVALID), ("dotted.example.com", PUBLIC), ("dotted.example.com.", INTERNAL),
    ("\u00a0evo.example.com", INVALID), (f"[{PUBLIC_V4}]", INVALID), (f"[[{PUBLIC_V6}]]", INVALID),
    ("dott\u00e9.example.com", PUBLIC), ("dott\u00e9.example.com.", INTERNAL),
    ("", INVALID), (None, INVALID), (".", INVALID), ("[]", INVALID), (0, INVALID), (16843009, INVALID),
])
async def test_a_host(guard, host, expected):
    assert await guard.host_destination(host) == expected


async def test_a_host_is_looked_up_exactly_as_the_client_will_be_given_it(guard, dns):
    """The final dot and the case are part of the question, so neither is tidied away first. A host that is
    still to be tidied (a space around it, brackets) is not looked up at all."""
    for host in ("Evo.Example.com", "evo.example.com.", " evo.example.com", "[evo.example.com]",
                 "dott\u00e9.example.com."):
        await guard.host_destination(host)
    assert [name for name, _ in dns.asked] == [
        "Evo.Example.com", "evo.example.com.", "xn--dott-epa.example.com."]


#: 127.0.0.1, or another internal address, written as something else.
DISGUISES = ["2130706433", "0x7f000001", "0X7F000001", "0x7f.0.0.1", "0x7f.1", "127.1", "127.0.1",
             "0177.0.0.1", "017700000001", "0", "0x0", "00000000000000000000177.0.0.1", "127.0.0.1.",
             "127.0.0.1..", "2852039166", "0xa9fea9fe", "0251.0376.0251.0376", "169.254.43518", "10.1",
             "0xa.1", "3232235777", "::1", "[::1]", "0:0:0:0:0:0:0:1", "::ffff:7f00:1",
             "[::FFFF:127.0.0.1]", "\uff11\uff12\uff17.0.0.1", "127\u30020\u30020\u30021",
             "\u2460\u2461\u2466.0.0.1"]


@pytest.mark.parametrize("host", DISGUISES)
async def test_an_internal_address_written_as_something_else_is_never_public(guard, host):
    assert await guard.host_destination(host) in (INTERNAL, UNRESOLVED)
    assert await guard.host_destination(host.upper()) in (INTERNAL, UNRESOLVED)


async def test_the_control_the_system_does_read_those_numbers(guard):
    """Without it the list above could be green because nothing was read at all."""
    for host in ("2130706433", "0x7f000001", "127.1", "0177.0.0.1"):
        assert await guard.host_destination(host) == INTERNAL
    assert await guard.host_destination("16843009") == PUBLIC            # 1.1.1.1, as one number


async def test_our_own_name_is_ours_however_it_is_written(dns):
    guard = OutboundGuard(resolver=dns, own_urls=(
        lambda: "https://PANEL.example.com.:8443/x", lambda: "", lambda: " ",
        lambda: "no-scheme.example.com:8443/x", lambda: "//no-scheme.example.com",
        lambda: "https://caf\u00e9.example.com"))
    assert guard.own_names() == {"panel.example.com", "xn--caf-dma.example.com", "no-scheme.example.com"}
    dns.table["xn--caf-dma.example.com"] = [PUBLIC_V4]
    for host in ("caf\u00e9.example.com", "CAF\u00c9.example.com", "xn--caf-dma.example.com",
                 "\uff30anel.example.com", "panel\u3002example.com", "no-scheme.example.com."):
        assert await guard.host_destination(host) == INTERNAL
    assert dns.asked == []                                               # nobody was asked


async def test_our_own_name_is_ours_as_a_url_and_as_a_host(dns):
    dns.table["xn--fa-hia.example.com"] = [PUBLIC_V4]
    guard = OutboundGuard(own_urls=(lambda: "https://fa\u00df.example.com",), resolver=dns)
    assert guard.own_names() == {"xn--fa-hia.example.com", "fass.example.com"}
    assert await guard.url_destination("https://fa\u00df.example.com/") == INTERNAL
    assert await guard.host_destination("fa\u00df.example.com") == INTERNAL
    # a name with one form only is still ours in that one
    guard = OutboundGuard(own_urls=(lambda: "https://\u2603.example.com",), resolver=dns)
    assert guard.own_names() == {"xn--n3h.example.com"}


@pytest.mark.parametrize("failure", [RuntimeError, ValueError, UnicodeError, OSError, KeyError, TypeError])
async def test_when_our_own_names_cannot_be_read_any_name_may_be_one(dns, failure):
    """Whatever the reader raises: a `ValueError` is not «an address nobody could parse»."""
    def broken():
        raise failure("words")
    for readers in ((broken,), (lambda: "https://panel.example.com", broken)):
        guard = OutboundGuard(own_urls=readers, resolver=dns)
        assert await guard.host_destination("evo.example.com") == INTERNAL
        assert await guard.url_destination("https://evo.example.com") == INTERNAL
    assert dns.asked == []


@pytest.mark.parametrize("answer", ["https://[broken", "https://", "https://:8443/", "https://.", "/x?y",
                                    None, 0, b"https://panel.example.com", "https://" + "\u00e9" * 80,
                                    "https:", "HTTP:", "https:/panel.example.com", "http:panel.example.com",
                                    "https//panel.example.com", "https://https/",
                                    "https://panel.example.com,https://other.example.com",
                                    "panel.example.com,other.example.com",
                                    "panel.example.com\uff0cother.example.com",
                                    "https://panel.example.com https://other.example.com",
                                    "https://*.example.com"])
async def test_an_address_of_ours_that_names_no_host_refuses_everything(dns, answer):
    """Half an address and a list of them among it: the name read there would be nobody's."""
    guard = OutboundGuard(own_urls=(lambda: answer,), resolver=dns)
    assert await guard.host_destination("evo.example.com") == INTERNAL
    assert dns.asked == []


def test_every_kind_of_host_can_be_ours():
    """The control of the refusals above."""
    guard = OutboundGuard(own_urls=(
        lambda: "https://https.example.com", lambda: "http://a_b-1.example.com:8080/x,y", lambda: PUBLIC_V4,
        lambda: f"https://[{PUBLIC_V6}]:8443/", lambda: "chat-server:8080"))
    assert guard.own_names() == {"https.example.com", "a_b-1.example.com", PUBLIC_V4, PUBLIC_V6,
                                 "chat-server"}


@pytest.mark.parametrize("blank", ["", "  "])
async def test_a_blank_address_of_ours_is_one_we_do_not_have(dns, blank):
    guard = OutboundGuard(own_urls=(lambda: blank,), resolver=dns)
    assert await guard.host_destination("evo.example.com") == PUBLIC


def test_a_deployment_must_say_where_it_is_published():
    with pytest.raises(TypeError):
        OutboundGuard()                                                  # type: ignore[call-arg]


@pytest.mark.parametrize("answer", [[], None, OSError("x"), RuntimeError("x"), ValueError("x")])
async def test_a_lookup_that_gives_no_address_is_unresolved(answer):
    async def resolver(host, port):
        if isinstance(answer, Exception):
            raise answer
        return answer
    guard = OutboundGuard(own_urls=(), resolver=resolver)
    assert await guard.host_destination("evo.example.com") == UNRESOLVED


def _breaks_midway():
    yield PUBLIC_V4
    raise RuntimeError("words")


@pytest.mark.parametrize("answer,expected", [
    (lambda: iter(()), UNRESOLVED), (lambda: (a for a in ()), UNRESOLVED), (lambda: map(str, []), UNRESOLVED),
    (lambda: {}.keys(), UNRESOLVED), (_breaks_midway, UNRESOLVED), (lambda: 7, UNRESOLVED),
    (lambda: (a for a in (PUBLIC_V4, "127.0.0.1")), INTERNAL),
    (lambda: (a for a in (PUBLIC_V4, OTHER_V4)), PUBLIC),                # the control
])
async def test_a_lazy_answer_is_read_before_it_counts(answer, expected):
    """An iterator is never blank to a truth test, and «every one of nothing» is true."""
    async def resolver(host, port):
        return answer()
    guard = OutboundGuard(own_urls=(), resolver=resolver)
    assert await guard.host_destination("evo.example.com") == expected
    assert await guard.url_destination("https://evo.example.com") == expected


@pytest.mark.parametrize("answer", ["1.1.1.1", [PUBLIC_V4, None], [PUBLIC_V4, ""], [b"\x01\x01\x01\x01"]])
async def test_an_answer_nobody_can_read_is_not_public(answer):
    async def resolver(host, port):
        return answer
    guard = OutboundGuard(own_urls=(), resolver=resolver)
    assert await guard.host_destination("evo.example.com") == INTERNAL


async def test_a_dns_server_that_never_answers_does_not_hold_the_caller():
    import asyncio

    async def never(host, port):
        await asyncio.Event().wait()
    guard = OutboundGuard(own_urls=(), resolver=never, resolve_timeout_s=0.01)
    assert await asyncio.wait_for(guard.host_destination("evo.example.com"), 1) == UNRESOLVED


async def test_the_systems_resolver_is_the_lookup_the_connections_make(monkeypatch):
    async def answers(host, port):
        return [(socket.AF_INET6, "fe80::1%eth0"), (socket.AF_INET, PUBLIC_V4),
                (socket.AF_INET, PUBLIC_V4)]
    monkeypatch.setattr(net, "resolve_addresses", answers)
    assert await system_resolver("evo.example.com", 443) == ["fe80::1", PUBLIC_V4]
    assert OutboundGuard(own_urls=()).resolver is system_resolver
    assert OutboundGuard(own_urls=()).is_public is address_is_public
    assert await OutboundGuard(own_urls=()).host_destination("evo.example.com") == INTERNAL


# ── a URL ────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("url,expected", [
    ("https://evo.example.com", PUBLIC), ("http://evo.example.com:8080/x?y=1#z", PUBLIC),
    ("hTTpS://EVO.example.com./", PUBLIC), (f"https://[{PUBLIC_V6}]:8443/", PUBLIC),
    ("https://evo.example.com:0/", PUBLIC),
    ("http://127.0.0.1:8099", INTERNAL), ("HTTP://LOCALHOST/", INTERNAL), ("http://[::1]:80", INTERNAL),
    ("http://[::ffff:127.0.0.1]", INTERNAL), ("http://[::127.0.0.1]", INTERNAL),
    ("http://[2002:7f00:1::]", INTERNAL), ("http://[64:ff9b::7f00:1]", INTERNAL),
    ("http://[fec0::1]", INTERNAL), ("http://[fe80::1]/", INTERNAL),
    ("http://0x7f000001/", INTERNAL), ("http://2130706433/", INTERNAL), ("http://127.1/", INTERNAL),
    ("http://127.0.0.1./", UNRESOLVED), ("http://169.254.169.254/latest", INTERNAL),
    ("https://dotted.example.com/", PUBLIC), ("https://dotted.example.com./", INTERNAL),
    ("https://dott\u00e9.example.com./", INTERNAL),
    ("http://chat-server:8080", INTERNAL), ("https://panel.example.com.", INTERNAL),
    ("http://evo.example.com@127.0.0.1/", INVALID), ("https://user:pw@example.com/", INVALID),
    ("https://user@example.com", INVALID), ("https://:pw@example.com", INVALID),
    ("http://evo.example.com\\@127.0.0.1/", INVALID), ("http://@127.0.0.1/", INTERNAL),
    ("http://0177.0.0.1/", INVALID), ("ftp://evo.example.com", INVALID),
    ("file:///etc/hostname", INVALID), ("gopher://127.0.0.1", INVALID), ("javascript:alert(1)", INVALID),
    ("evo.example.com", INVALID), ("//evo.example.com", INVALID), ("http:evo.example.com", INVALID),
    ("http:///x", INVALID), (" http://evo.example.com", INVALID), ("http://evo.example.com\n", INVALID),
    ("https://evo.example.com:port/", INVALID), ("http://[::1", INVALID), ("", INVALID), (None, INVALID),
    (b"https://evo.example.com", INVALID), (httpx.URL("https://evo.example.com"), INVALID),
    ("http://%31%32%37.0.0.1/", UNRESOLVED), ("http://unknown.example.com", UNRESOLVED),
])
async def test_a_url(guard, url, expected):
    assert await guard.url_destination(url) == expected


@pytest.mark.parametrize("name", ["xn--a.example.com", "xn--.example.com", "xn--zz--zz.example.com"])
async def test_a_name_the_client_cannot_read_is_not_one_it_can_be_sent_to(guard, dns, name):
    dns.table[name] = [PUBLIC_V4]
    assert await guard.url_destination(f"https://{name}/") == INVALID
    assert dns.asked == []
    answer = httpx.MockTransport(lambda request: httpx.Response(200))
    async with httpx.AsyncClient(transport=answer, trust_env=False) as client:
        with pytest.raises(UnicodeError):
            await client.get(f"https://{name}/")


@pytest.mark.parametrize("url", ["http://[fe80::1%25lo]/", "http://[fe80::1%lo]/", "http://[::1%25lo]/"])
async def test_a_url_with_an_ipv6_zone_is_never_public(guard, url):
    assert await guard.url_destination(url) != PUBLIC


@pytest.mark.parametrize("url", ["https://xn--fa-hia.example.com/", "https://fa\u00df.example.com/"])
async def test_the_name_checked_is_the_one_the_client_connects_to(guard, dns, url):
    assert httpx.URL(url).raw_host == b"xn--fa-hia.example.com"
    assert await guard.url_destination(url) == INTERNAL
    assert dns.asked == [("xn--fa-hia.example.com", 443)]


@pytest.mark.parametrize("url", [
    "https://evo.example.com/", "https://evo.example.com./", "https://EVO.example.com/",
    "https://fa\u00df.example.com./", "http://caf%C3%A9.example.com/", "http://2130706433/",
    "http://evo.example.com../", "http://a_b.example.com./",
])
async def test_the_lookup_of_the_check_is_the_lookup_of_the_connection(monkeypatch, url):
    """Over the real client and the real transport: the two ask the system the same thing, byte for byte."""
    asked: "list[tuple]" = []

    async def lookup(host, port):
        asked.append((host, port))
        return [(socket.AF_INET, PUBLIC_V4)]

    async def connect(address, port, **kw):
        raise httpcore.ConnectError("no network in a unit test")
    monkeypatch.setattr(net, "resolve_addresses", lookup)
    monkeypatch.setattr(net, "_open_tcp", connect)
    guard = OutboundGuard(own_urls=())
    assert await guard.url_destination(url) == PUBLIC
    async with httpx.AsyncClient(transport=guard.public_transport(), trust_env=False) as client:
        with pytest.raises(httpx.ConnectError):
            await client.get(url)
    checked, connected = asked
    assert checked == connected


async def test_the_port_asked_for_is_the_urls(guard, dns):
    for url in ("https://evo.example.com", "http://evo.example.com", "http://evo.example.com:8081"):
        await guard.url_destination(url)
    assert [port for _, port in dns.asked] == [443, 80, 8081]


# ── a stored configuration ───────────────────────────────────────────────────
def test_the_entries_that_name_an_address():
    config = {"base_url": "x", "INSTANCE_URL": "y", "endpoint": "http://z", "token": "k", "url": " ",
              "webhook_url": None, "note": "see http://here", "port": 1, 7: "ws://w", "server_url": 5}
    assert address_fields(config) == {"base_url": "x", "INSTANCE_URL": "y", "endpoint": "http://z",
                                      "note": "see http://here", 7: "ws://w", "server_url": 5}


@pytest.mark.parametrize("stored,expected", [
    ({"host": "inside.example.com", PUBLIC_ONLY_KEY: True}, True),
    ({"host": "127.1", PUBLIC_ONLY_KEY: True}, True),
    ({"host": "evo.example.com", PUBLIC_ONLY_KEY: True}, False),
    ({"host": "dotted.example.com.", PUBLIC_ONLY_KEY: True}, True),
    ({PUBLIC_ONLY_KEY: True}, True), ({"host": "", PUBLIC_ONLY_KEY: True}, True),     # it names nobody
    (MappingProxyType({"host": "127.1", PUBLIC_ONLY_KEY: True}), True),
    ({"host": "inside.example.com"}, False), ({"host": "inside.example.com", PUBLIC_ONLY_KEY: 1}, False),
    ({"host": "unknown.example.com"}, False), (None, False), ("inside.example.com", False),
])
async def test_a_marked_destination_that_is_no_channel(guard, stored, expected):
    assert await guard.marked_host_is_internal(stored, port=587) is expected
    assert await guard.marked_host_is_internal(stored, port=587, allow_unresolved=True) is expected


async def test_a_mail_server_whose_name_gives_no_address_is_refused_unless_it_is_asked_for(dns):
    async def slow(host, port):
        raise TimeoutError
    stored = {"host": "unknown.example.com", PUBLIC_ONLY_KEY: True}
    for resolver in (dns, slow):
        guard = OutboundGuard(own_urls=(), resolver=resolver)
        assert await guard.marked_host_is_internal(stored, port=587) is True
        assert await guard.marked_host_is_internal(stored, port=587, allow_unresolved=True) is False


@pytest.mark.parametrize("option", ["false", "true", 1, None])
async def test_only_true_asks_for_the_option(guard, option):
    stored = {"host": "unknown.example.com", PUBLIC_ONLY_KEY: True}
    assert await guard.marked_host_is_internal(stored, port=587, allow_unresolved=option) is True


@pytest.mark.parametrize("host", [" 127.0.0.1", "\t127.0.0.1", "[127.0.0.1]", " inside.example.com",
                                  "inside.example.com ", "[inside.example.com]", " [::1]", "[[::1]]"])
async def test_the_option_is_not_for_a_host_that_is_still_to_be_tidied(guard, host):
    stored = {"host": host, PUBLIC_ONLY_KEY: True}
    assert await guard.marked_host_is_internal(stored, port=587, allow_unresolved=True) is True


async def test_a_check_that_broke_is_refused_with_the_option_too(dns):
    def broken(*args):
        raise ValueError("words")
    stored = {"host": "evo.example.com", PUBLIC_ONLY_KEY: True}
    for guard in (OutboundGuard(own_urls=(broken,), resolver=dns),
                  OutboundGuard(own_urls=(), resolver=dns, is_public=broken)):
        assert await guard.marked_host_is_internal(stored, port=587, allow_unresolved=True) is True


# ── the connection ───────────────────────────────────────────────────────────
async def test_the_transport_refuses_the_address_it_is_about_to_connect_to(monkeypatch, guard):
    """A literal, and a name whose answer moved after it was approved."""
    async def moved(host, port):
        return [(socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::ffff:10.0.0.1")]
    opened: "list[tuple]" = []

    async def connect(address, port, **kw):
        opened.append((address, port))
        raise httpcore.ConnectError("no network in a unit test")
    monkeypatch.setattr(net, "resolve_addresses", moved)
    monkeypatch.setattr(net, "_open_tcp", connect)
    assert await guard.url_destination("http://evo.example.com/") == PUBLIC
    async with httpx.AsyncClient(transport=guard.public_transport(), trust_env=False) as client:
        for url in ("http://127.0.0.1:1/", "http://[::1]:1/", "http://evo.example.com/",
                    "https://evo.example.com/", "http://[::ffff:127.0.0.1]/"):
            with pytest.raises(httpx.ConnectError):
                await client.get(url)
        assert opened == []
        with pytest.raises(httpx.ConnectError):
            await client.get(f"http://{PUBLIC_V4}/")
    assert opened == [(PUBLIC_V4, 80)]                                   # the control: a public one


@pytest.mark.parametrize("address", ["10.0.0.1", "evo.example.com", f"{PUBLIC_V4}%eth0", "", None])
async def test_a_refused_connection_says_so_and_names_nothing(monkeypatch, guard, address):
    async def connect(*args, **kw):
        raise AssertionError("it was connected to")
    monkeypatch.setattr(net, "_open_tcp", connect)
    with pytest.raises(httpcore.ConnectError) as refused:
        await guard.open_public(address, 80)
    assert str(refused.value) == REFUSED_ERROR


def test_with_no_place_for_the_check_there_is_no_transport(monkeypatch, guard):
    monkeypatch.setattr(net, "install_backend", lambda transport, backend: False)
    with pytest.raises(GatewayError, match=REFUSED_ERROR):
        guard.public_transport()


# ── the adapters ─────────────────────────────────────────────────────────────
@pytest.fixture
def wire(monkeypatch):
    """Every request an adapter makes, answered by `answers`, over the REAL client."""
    seen: "list[str]" = []
    answers: "dict[str, httpx.Response]" = {}

    def handle(request):
        seen.append(str(request.url))
        return answers.get(str(request.url)) or httpx.Response(
            200, json={"key": {"id": "m1"}, "messages": [{"id": "m1"}]})

    def client(config=None, *, timeout=None, **kw):
        kw["transport"] = httpx.MockTransport(handle)
        return httpx.AsyncClient(timeout=5, **kw)
    for module in (cloud, evolution, net):
        monkeypatch.setattr(module, "build_async_client", client)
    return seen, answers


def _channel(guard, cls=EvolutionChannel, *, base_url="https://evo.example.com", public_only=True, **kw):
    guarded = guard.guarded_channel_class(cls, public_only=public_only, **kw)
    return guarded(ChannelConfig(base_url=base_url, token="k", instance="i", secret="s"))


#: Every coroutine an adapter has, and what a refusal looks like. A new one has to be put here.
CALLS = {
    "send": (("contact-1", OutboundMessage(text="hi")), "result"),
    "send_typing": (("contact-1",), False),
    "fetch_media": ((MediaRef(ref="m"),), GatewayError),
    "group_info": (("room-1",), ((), (), "")),
    "group_participants": (("room-1",), ((), ())),
}


def _calls(cls):
    return sorted(name for name, member in inspect.getmembers(cls, inspect.iscoroutinefunction)
                  if not name.startswith("_"))


def test_the_table_below_has_every_call_of_both_adapters():
    assert set(_calls(EvolutionChannel)) | set(_calls(WhatsAppCloudChannel)) == set(CALLS)


@pytest.mark.parametrize("cls,name", [(cls, name) for cls in (EvolutionChannel, WhatsAppCloudChannel)
                                      for name in _calls(cls)])
@pytest.mark.parametrize("base_url", ["https://evo.example.com", "http://unknown.example.com", ""])
async def test_a_marked_address_that_moved_inside_is_refused_at_every_call(guard, dns, wire, caplog, cls,
                                                                           name, base_url):
    channel = _channel(guard, cls, base_url="https://evo.example.com")
    channel._guard_config.base_url = base_url
    dns.table["evo.example.com"] = ["127.0.0.1"]                         # it moved since it was saved
    args, refusal = CALLS[name]
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        if refusal is GatewayError:
            with pytest.raises(GatewayError, match=REFUSED_ERROR):
                await getattr(channel, name)(*args)
        else:
            answer = await getattr(channel, name)(*args)
            if refusal == "result":
                assert (answer.ok, answer.error, answer.message_ids) == (False, REFUSED_ERROR, [])
            else:
                assert answer == refusal
    assert wire[0] == []                                                 # nothing went out
    reason = {"https://evo.example.com": INTERNAL, "": INVALID}.get(base_url, UNRESOLVED)
    assert [r.getMessage() for r in caplog.records if r.name == LOGGER] == [
        f"event=outbound_address_refused surface=channel_use reason={reason}"]


async def test_a_marked_public_address_goes_out_as_the_adapter_would(guard, wire):
    seen, answers = wire
    channel = _channel(guard)
    assert (await channel.send("contact-1", OutboundMessage(text="hi"))).ok
    assert await channel.send_typing("contact-1") is True
    answers["https://evo.example.com/chat/getBase64FromMediaMessage/i"] = httpx.Response(
        200, json={"base64": "Ynl0ZXM="})
    assert await channel.fetch_media(MediaRef(ref="m")) == b"bytes"
    assert await channel.group_participants("room-1") == ((), ())
    assert len(seen) == 5 and all(url.startswith("https://evo.example.com/") for url in seen)


async def test_an_address_with_no_mark_is_not_asked_about(guard, dns, wire):
    seen, _ = wire
    channel = _channel(guard, base_url="http://127.0.0.1:8081", public_only=False)
    assert (await channel.send("contact-1", OutboundMessage(text="hi"))).ok
    assert await channel.send_typing("contact-1") is True
    assert await channel.group_info("room-1") == ((), (), "")
    assert seen[0] == "http://127.0.0.1:8081/message/sendText/i" and len(seen) == 4
    assert dns.asked == []


async def test_a_send_that_is_redirected_inside_does_not_follow(guard, wire):
    seen, answers = wire
    address = "https://evo.example.com/message/sendText/i"
    answers[address] = httpx.Response(302, headers={"location": "http://127.0.0.1:4040/api"})
    assert (await _channel(guard).send("contact-1", OutboundMessage(text="hi"))).ok is False
    assert set(seen) == {address}


@pytest.mark.parametrize("public_only", [True, False])
@pytest.mark.parametrize("target,reason", [
    ("http://127.0.0.1:4040/api", INTERNAL), ("http://inside.example.com/x", INTERNAL),
    ("http://0x7f000001/", INTERNAL), ("http://unknown.example.com/x", UNRESOLVED),
    ("file:///etc/hostname", INVALID), ("", INVALID), (None, INVALID),
])
async def test_a_public_server_cannot_send_the_media_download_inside(guard, wire, caplog, public_only,
                                                                     target, reason):
    """The second URL is the answer of whoever that server is, so it is held with no mark too."""
    seen, answers = wire
    answers["https://evo.example.com/m"] = httpx.Response(200, json={"url": target})
    channel = _channel(guard, WhatsAppCloudChannel, public_only=public_only)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        with pytest.raises(GatewayError, match=REFUSED_ERROR):
            await channel.fetch_media(MediaRef(ref="m"))
    assert seen == ["https://evo.example.com/m"]
    assert [r.getMessage() for r in caplog.records if r.name == LOGGER] == [
        f"event=outbound_address_refused surface=channel_media reason={reason}"]


async def test_a_public_media_url_is_downloaded_and_a_redirect_is_not_followed(guard, wire):
    seen, answers = wire
    answers["https://evo.example.com/m"] = httpx.Response(
        200, json={"url": "https://cdn.example.com/f"})
    answers["https://cdn.example.com/f"] = httpx.Response(200, content=b"bytes")
    channel = _channel(guard, WhatsAppCloudChannel)
    assert await channel.fetch_media(MediaRef(ref="m")) == b"bytes"
    answers["https://cdn.example.com/f"] = httpx.Response(
        302, headers={"location": "http://127.0.0.1:4040/api"})
    with pytest.raises(httpx.HTTPStatusError):
        await channel.fetch_media(MediaRef(ref="m"))
    assert not any("127.0.0.1" in url for url in seen)


async def test_the_media_download_connects_through_the_guard(monkeypatch, guard):
    """Not the mock: the client the guarded download builds carries the transport that checks, and no
    proxy of the environment."""
    built: "list[dict]" = []

    def client(config=None, *, timeout=None, **kw):
        built.append(kw)
        raise RuntimeError("built")
    monkeypatch.setattr(net, "build_async_client", client)
    with pytest.raises(RuntimeError, match="built"):
        await _channel(guard, WhatsAppCloudChannel).fetch_media(MediaRef(ref="m"))
    assert built[0]["trust_env"] is False
    assert built[0]["transport"].backend._opener == guard.open_public


async def test_an_operators_own_address_downloads_as_the_adapter_would(guard, wire):
    seen, answers = wire
    answers["http://127.0.0.1:9000/m"] = httpx.Response(200, json={"url": "http://127.0.0.1:9000/f"})
    answers["http://127.0.0.1:9000/f"] = httpx.Response(200, content=b"bytes")
    channel = _channel(guard, WhatsAppCloudChannel, base_url="http://127.0.0.1:9000", public_only=False)
    assert await channel.fetch_media(MediaRef(ref="m")) == b"bytes" and len(seen) == 2


def _guards_that_cannot_tell(dns):
    def broken(*args):
        raise ValueError("words")

    async def unreadable(host, port):
        return ["127.0.0.1", None]
    return {"own_urls": OutboundGuard(own_urls=(broken,), resolver=dns),
            "is_public": OutboundGuard(own_urls=(), resolver=dns, is_public=broken),
            "no_verdict": OutboundGuard(own_urls=(), resolver=dns, is_public=lambda address: None),
            "resolver": OutboundGuard(own_urls=(), resolver=unreadable)}


@pytest.mark.parametrize("what", ["own_urls", "is_public", "no_verdict", "resolver"])
async def test_a_check_that_broke_does_not_make_an_address_the_operators(dns, wire, what):
    """With no mark a KNOWN internal address downloads as the adapter would. «The check broke» is refused
    under the same word, and must not open that door."""
    channel = _channel(_guards_that_cannot_tell(dns)[what], WhatsAppCloudChannel, public_only=False)
    with pytest.raises(GatewayError, match=REFUSED_ERROR):
        await channel.fetch_media(MediaRef(ref="m"))
    assert wire[0] == []


async def test_a_refusal_is_told_to_whoever_asked_and_stands_whatever_they_do(guard, wire, caplog):
    told: "list[tuple]" = []
    channel = _channel(guard, base_url="http://127.0.0.1", on_refused=lambda *a: told.append(a))
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        assert (await channel.send("contact-1", OutboundMessage(text="hi"))).error == REFUSED_ERROR
    assert told == [("channel_use", INTERNAL)] and caplog.records == []

    def broken(surface, state):
        raise RuntimeError("words")
    channel = _channel(guard, base_url="http://127.0.0.1", on_refused=broken)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        assert (await channel.send("contact-1", OutboundMessage(text="hi"))).error == REFUSED_ERROR
    assert [r.getMessage() for r in caplog.records] == [
        "event=outbound_address_refused surface=channel_use reason=internal"]
    assert wire[0] == []


def test_the_guarded_adapter_is_the_adapter_by_name_and_by_kind(guard):
    for cls in (EvolutionChannel, WhatsAppCloudChannel):
        guarded = guard.guarded_channel_class(cls, public_only=True)
        assert issubclass(guarded, cls) and guarded is not cls
        assert (guarded.__name__, guarded.__qualname__) == (cls.__name__, cls.__qualname__)


def test_an_adapter_whose_calls_are_not_known_is_not_wrapped(guard):
    with pytest.raises(GatewayError, match="TelegramChannel"):
        guard.guarded_channel_class(TelegramChannel, public_only=True)


def test_no_line_carries_the_address(guard, caplog):
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        oa.note_refused("a_door", INTERNAL)
    assert json.dumps([r.getMessage() for r in caplog.records]) == json.dumps(
        ["event=outbound_address_refused surface=a_door reason=internal"])
