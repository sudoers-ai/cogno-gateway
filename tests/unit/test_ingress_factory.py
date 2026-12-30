"""From a stored row to a live channel: what authenticates each one, and what is never built."""

import asyncio
import hashlib
import hmac
import itertools
import json
import logging
import random
from functools import partial

import pytest

from cogno_gateway import (
    ChunkPacing,
    EvolutionChannel,
    GatewayError,
    OutboundMessage,
    SendResult,
    TelegramChannel,
    WebChannel,
    WhatsAppCloudChannel,
)
from cogno_gateway.ingress.capabilities import proof_is_a_header
from cogno_gateway.ingress.factory import (
    KNOWN_PROVIDERS,
    ChannelChangeRef,
    UnreadableCredentials,
    build_channel,
    build_registry,
    register_row,
    sync_channel,
)
from cogno_gateway.ingress.registry import ChannelRegistry
from cogno_gateway.ingress.stored import InMemoryChannelConfigStore, StoredChannelConfig
from cogno_gateway.outbound_address import OutboundGuard
from cogno_gateway.relay.send_ledger import LedgerSettings, SendLedger, wrap_channel

from tests.unit.relay_doubles import FakeRedis

LOG = "cogno_gateway.ingress.factory"
SECRET = "s3cr3t-lock"
BODY = b'{"any": "body"}'
API = "https://evo.example.com"


class Guard:
    """Stands for the host's ``guarded_channel_class``: records what it was asked to hold."""

    def __init__(self):
        self.asked = []

    def __call__(self, cls, *, public_only, tenant_id):
        self.asked.append((cls.__name__, public_only, tenant_id))
        return cls


def row(provider="telegram", creds=None, *, tenant="fern", key="door-1", enabled=True, **fields):
    blob = creds if isinstance(creds, (str, bytes)) else json.dumps(
        {"token": "bot-token", "base_url": API, "instance": "one", "secret": SECRET, **fields}
        if creds is None else creds)
    return StoredChannelConfig(tenant, provider, blob, key, enabled)


def build(cfg, **options):
    return build_channel(cfg, **{"guarded_class": Guard(), "digest": lambda tenant: "sha-" + tenant[:1],
                                 **options})


def lines(caplog):
    """What this module logged: an adapter writes a line of its own when it has no secret."""
    return [r.getMessage() for r in caplog.records if r.name == LOG]


def signed(body, secret=SECRET):
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def headers(body=BODY, secret=SECRET):
    """What a correct caller of ANY of the channels would send."""
    return {"apikey": secret, "x-telegram-bot-api-secret-token": secret, "x-webchat-secret": secret,
            "x-hub-signature-256": signed(body, secret)}


# ── which adapter, and what its check is worth ──
ADAPTERS = {
    "telegram": (TelegramChannel, "the caller"),
    "whatsapp_evo": (EvolutionChannel, "the caller"),
    "whatsapp": (EvolutionChannel, "the caller"),
    "evolution": (EvolutionChannel, "the caller"),
    "whatsapp_cloud": (WhatsAppCloudChannel, "the caller and the body"),
    "cloud": (WhatsAppCloudChannel, "the caller and the body"),
    "meta": (WhatsAppCloudChannel, "the caller and the body"),
    "web": (WebChannel, "the caller"),
}


def test_every_accepted_provider_is_in_the_table():
    assert set(ADAPTERS) == KNOWN_PROVIDERS


@pytest.mark.parametrize("provider", sorted(ADAPTERS))
def test_the_adapter_of_a_provider_and_what_it_authenticates(provider):
    adapter, proves = ADAPTERS[provider]
    channel = build(row(provider.upper()))
    assert type(channel) is adapter
    assert channel.verify(headers=headers(), body=BODY) is True
    assert channel.verify(headers=headers(secret="wrong"), body=BODY) is False
    other_body_passes = channel.verify(headers=headers(), body=b"another body")
    assert other_body_passes is (proves == "the caller")
    # so before a body is read a wrong secret can be told from a right one, or it cannot
    assert channel.verify(headers=headers(), body=b"") is proof_is_a_header(provider) is other_body_passes
    assert channel.verify(headers=headers(secret="wrong"), body=b"") is False


SAYS = {
    "telegram": lambda who: {"message": {"message_id": 1, "chat": {"id": who, "type": "private"}, "text": "hi"}},
    "whatsapp_evo": lambda who: {"event": "messages.upsert", "data": {
        "key": {"remoteJid": who, "id": "m1", "fromMe": False}, "message": {"conversation": "hi"},
        "messageType": "conversation"}},
    "whatsapp_cloud": lambda who: {"entry": [{"changes": [{"value": {"messages": [
        {"from": who, "id": "m1", "type": "text", "text": {"body": "hi"}}]}}]}]},
    "web": lambda who: {"session_id": who, "message": "hi", "message_id": "m1"},
}


@pytest.mark.parametrize("provider", sorted(SAYS))
def test_a_verified_delivery_still_names_its_own_sender(provider):
    """The secret authenticates the delivery. Who wrote it is a field of the body."""
    channel = build(row(provider))
    assert channel.verify(headers=headers(), body=BODY)
    assert channel.parse_inbound(SAYS[provider]("447700900123")).sender == "447700900123"


@pytest.mark.parametrize("provider", ["signal", "", None, "whatsapp evo", "x\nevent=y"])
def test_an_unknown_provider_builds_nothing(provider, caplog):
    with caplog.at_level(logging.WARNING, LOG):
        assert build(row(provider)) is None
    name = "signal" if provider == "signal" else "-"
    assert lines(caplog) == [f"event=channel_unknown_provider provider={name} tenant_sha=sha-f"]


# ── a channel with no secret ──
@pytest.mark.parametrize("secret", ["", "  ", None])
@pytest.mark.parametrize("provider", sorted(ADAPTERS))
def test_a_channel_with_no_secret_rejects_every_delivery(provider, secret, caplog):
    with caplog.at_level(logging.WARNING, LOG):
        channel = build(row(provider, secret=secret))
    assert lines(caplog) == [
        f"event=channel_secret_missing provider={provider} tenant_sha=sha-f"]
    for sent in ({}, headers(secret=""), headers(secret="  "), headers(), headers(secret="None")):
        assert channel.verify(headers=sent, body=BODY) is False


def test_only_the_providers_named_may_run_without_one(caplog):
    allowed = {"allow_unverified": ("WEB",)}
    with caplog.at_level(logging.WARNING, LOG):
        assert build(row("web", secret=""), **allowed).verify(headers={}, body=BODY) is True
        assert lines(caplog) == []
        for other in ("telegram", "whatsapp_evo", "whatsapp_cloud"):
            assert build(row(other, secret=""), **allowed).verify(headers={}, body=BODY) is False
    # a secret that IS configured is still checked
    assert build(row("web"), **allowed).verify(headers={}, body=BODY) is False
    assert build(row("web", secret=" "), **allowed).verify(headers={}, body=BODY) is False


#: Texts that look set and show nothing.
UNSEEN = ["  ", "\n", " \t\r\n", "\u00a0", "\u200b", "\u2060\u200d", "\ufeff ", "\x00", "\u202e\u00ad", "\u3000\u2003"]


@pytest.mark.parametrize("secret", UNSEEN, ids=ascii)
@pytest.mark.parametrize("provider", sorted(ADAPTERS))
@pytest.mark.parametrize("allowed", [(), tuple(ADAPTERS)], ids=["none may run open", "all may"])
def test_a_secret_nobody_can_see_opens_no_channel(provider, allowed, secret, caplog):
    with caplog.at_level(logging.WARNING, LOG):
        channel = build(row(provider, secret=secret), allow_unverified=allowed)
    assert lines(caplog) == [f"event=channel_secret_missing provider={provider} tenant_sha=sha-f"]
    for sent in ({}, headers(secret=""), headers(secret=secret), headers(secret=secret.strip()), headers()):
        assert channel.verify(headers=sent, body=BODY) is False
    # a real one is given to the adapter as it was written, whatever is around it
    padded = f" {SECRET}\u200b"
    assert build(row(provider, secret=padded), allow_unverified=allowed).verify(
        headers=headers(secret=padded), body=BODY) is True


@pytest.mark.parametrize("token", ["", *UNSEEN], ids=ascii)
def test_a_token_nobody_can_see_is_no_token(token, caplog):
    """An adapter does not take a row with none, and a channel that looks live and can send nothing is a place to
    send to for whoever asks the registry."""
    for provider in sorted(set(ADAPTERS) - {"web"}):
        with caplog.at_level(logging.WARNING, LOG):
            assert build(row(provider, token=token)) is None
        assert lines(caplog) == [f"event=channel_build_failed provider={provider} tenant_sha=sha-f error=GatewayError"]
        caplog.clear()
    assert build(row("web", token=token)) is not None, "the widget has no request of its own"


def test_what_answers_the_cloud_apis_handshake_is_no_blank_either():
    for word, answer in (("\u200b ", None), ("", None), ("v-1", "9")):
        channel = build(row("meta", verify_token=word))
        assert channel.verify_subscription(mode="subscribe", token=word, challenge="9") == answer


def test_one_name_is_not_a_collection_of_them():
    with pytest.raises(TypeError):
        build(row("web"), allow_unverified="telegram web")


# ── credentials ──
@pytest.mark.parametrize("blob", ["{", "null", "[]", '"text"', "7", "not json", b"\xff", "[" * 100_000,
                                  '{"n": ' + "9" * 5000 + "}"],
                         ids=["cut", "null", "list", "text", "number", "words", "bytes", "deep", "huge number"])
def test_credentials_that_cannot_be_read_are_an_error(blob):
    with pytest.raises(UnreadableCredentials) as said:
        build(row(creds=blob))
    assert isinstance(said.value, GatewayError) and said.value.__cause__ is None
    channel = build(row("web", blob), unreadable_as_empty=True, allow_unverified=("web",))
    assert channel.verify(headers={}, body=BODY) is True
    for almost in (1, "true", None):
        with pytest.raises(UnreadableCredentials):
            build(row(creds=blob), unreadable_as_empty=almost)


def _everything_behind(error):
    """Every text an exception, and each one it keeps behind it, holds in its arguments or attributes."""
    seen, texts, waiting = set(), [], [error]
    while waiting:
        one = waiting.pop()
        if one is None or id(one) in seen:
            continue
        seen.add(id(one))
        texts += [str(one), repr(one), repr(one.args), repr(vars(one))]
        waiting += [one.__cause__, one.__context__, *(a for a in one.args if isinstance(a, BaseException))]
    return texts


@pytest.mark.parametrize("blob", ['{"token": "planted-marker"', '["planted-marker"]', '"planted-marker"',
                                  "planted-marker", b"planted-marker\xff", '{"token": ["planted-marker"]}',
                                  '{"n": "planted-marker", ' + "[" * 100_000],
                         ids=["cut", "list", "text", "words", "bytes", "not a text", "deep"])
def test_the_error_keeps_nothing_of_the_credentials_it_could_not_read(blob):
    """A parser's error holds the whole document it was reading, and an exception raised while another is
    being handled holds that one."""
    with pytest.raises(UnreadableCredentials) as said:
        build(row(creds=blob))
    assert said.value.__cause__ is said.value.__context__ is None
    assert [text for text in _everything_behind(said.value) if "planted-marker" in text] == []


@pytest.mark.parametrize("blob", ['{"token": "planted-marker"', '["planted-marker"]', b"planted-marker\xff",
                                  '{"token": "planted-marker", "secret": 7}', '{"secret": ["planted-marker"]}'],
                         ids=["cut", "list", "bytes", "another field is not a text", "not a text"])
def test_no_frame_of_the_error_holds_the_credentials_it_refused(blob):
    """A collector that records the variables of every frame of a traceback writes them as ``repr`` does."""
    with pytest.raises(UnreadableCredentials) as said:
        build(row(creds=blob))
    held, step = {}, said.value.__traceback__
    while step is not None:
        if step.tb_frame.f_globals["__name__"].startswith("cogno_gateway."):
            held[step.tb_frame.f_code.co_name] = {name: repr(value) for name, value in step.tb_frame.f_locals.items()}
        step = step.tb_next
    assert list(held) == ["build_channel", "_credentials"]
    assert [(where, name) for where, names in held.items() for name, text in names.items()
            if "planted-marker" in text] == []


def test_the_option_does_not_touch_credentials_that_can_be_read():
    channel = build(row(), unreadable_as_empty=True)
    assert (channel._cfg.token, channel._cfg.secret) == ("bot-token", SECRET)
    assert build(row("web", secret=None), unreadable_as_empty=True).verify(headers=headers(), body=BODY) is False
    assert build(row(instance=77), unreadable_as_empty=True)._cfg.instance == 77


@pytest.mark.parametrize("name", ["token", "base_url", "instance", "secret"])
@pytest.mark.parametrize("value", [123456789, True, 0, ["x"], {"x": 1}], ids=str)
def test_a_credential_that_is_not_text_is_an_error_and_is_not_quoted(name, value):
    with pytest.raises(UnreadableCredentials) as said:
        build(row(**{name: value}))
    assert name in str(said.value) and "123456789" not in str(said.value)


def test_what_the_adapter_is_handed():
    channel = build(row("whatsapp_cloud", verify_token="v", graph_version="", other="x"))
    config = channel._cfg
    assert (config.token, config.base_url, config.instance, config.secret) == ("bot-token", API, "one", SECRET)
    assert config.extra == {"verify_token": "v"} and config.require_secret is True
    assert build(row("cloud", graph_version="v9"))._cfg.extra == {"graph_version": "v9"}
    assert build(row(instance=None))._cfg.instance == ""
    assert config.chunk_pacing == ChunkPacing() and config.accept_groups is False
    paced = ChunkPacing(enabled=True)
    assert build(row(), chunk_pacing=paced)._cfg.chunk_pacing is paced
    assert build(row("telegram", {"token": "t"}))._cfg.instance == ""


@pytest.mark.parametrize("creds", [{}, {"base_url": None}, {"base_url": ""}], ids=["absent", "null", "blank"])
def test_a_row_that_names_no_address_uses_the_providers_own(creds):
    """No address was typed, so there is none to guard, and the Cloud API's own is what is called."""
    creds = {"token": "t", "instance": "one", "secret": SECRET, **creds}
    channel = build(row("meta", creds), guarded_class=None)
    assert type(channel) is WhatsAppCloudChannel and channel._cfg.base_url == ""
    assert channel._base.startswith("https://graph.facebook.com/")
    assert build(row("telegram", creds))._cfg.base_url == ""


@pytest.mark.parametrize("blob", ["", None], ids=["blank", "none"])
def test_a_row_never_filled_in_is_a_channel_with_no_secret(blob):
    cfg = StoredChannelConfig("fern", "web", blob, "door-1")
    assert build(cfg).verify(headers=headers(), body=BODY) is False
    assert build(cfg, allow_unverified=("web",)).verify(headers={}, body=BODY) is True


def test_an_adapter_that_does_not_build_is_left_out_with_its_class_only(caplog):
    def broken(cls, **_):
        raise RuntimeError("https://evo.example.com/bot-token")

    with caplog.at_level(logging.WARNING, LOG):
        assert build(row("evolution"), guarded_class=broken) is None
    assert lines(caplog) == [
        "event=channel_build_failed provider=evolution tenant_sha=sha-f error=RuntimeError"]


# ── an address somebody typed ──
@pytest.mark.parametrize("mark,strict,trusting", [
    ({}, True, False), ({"public_only": True}, True, True), ({"public_only": False}, False, False),
    ({"public_only": "true"}, True, False), ({"public_only": None}, True, False), ({"public_only": 0}, True, False),
], ids=["none", "true", "false", "text", "null", "zero"])
def test_an_address_is_held_to_the_public_rule_unless_the_host_vouched_for_it(mark, strict, trusting):
    for options, public_only in (({}, strict), ({"trust_unmarked_address": True}, trusting),
                                 ({"trust_unmarked_address": 1}, strict)):
        guard = Guard()
        assert build(row("evolution", **mark), guarded_class=guard, **options) is not None
        assert guard.asked == ([("EvolutionChannel", True, "fern")] if public_only else [])
        guard = Guard()
        assert build(row("meta", **mark), guarded_class=guard, **options) is not None
        assert guard.asked == [("WhatsAppCloudChannel", public_only, "fern")]


def test_without_a_guard_a_typed_address_is_not_called(caplog):
    with caplog.at_level(logging.WARNING, LOG):
        assert build(row("evolution"), guarded_class=None) is None
        assert build(row("meta"), guarded_class=None) is None
        assert build(row("meta", public_only=False), guarded_class=None) is None
    assert [line.split()[-1] for line in lines(caplog)] == ["error=UnguardedAddress"] * 3
    assert API not in caplog.text
    assert build(row("evolution", public_only=False), guarded_class=None) is not None
    assert build(row("meta", base_url=""), guarded_class=None) is not None      # Meta's own address


async def test_the_librarys_own_guard_fits(monkeypatch):
    async def resolver(host, port):
        return ["10.0.0.7"]

    guard = OutboundGuard(own_urls=(), resolver=resolver)
    channel = build(row("evolution"), guarded_class=lambda cls, *, public_only, tenant_id:
                    guard.guarded_channel_class(cls, public_only=public_only))
    with pytest.raises(GatewayError, match="destination_not_public"):
        await channel.fetch_media(None)


# ── groups ──
def test_each_group_switch_is_its_own_and_literal(caplog):
    def takes(provider, **options):
        return build(row(provider, bot_username="fern_bot"), **options)._cfg.accept_groups

    assert takes("telegram", telegram_groups=True) and takes("whatsapp", whatsapp_groups=True)
    assert not takes("telegram", whatsapp_groups=True) and not takes("whatsapp", telegram_groups=True)
    for almost in (1, "true", None):
        assert not takes("telegram", telegram_groups=almost) and not takes("whatsapp", whatsapp_groups=almost)
    assert build(row(bot_username="fern_bot"), telegram_groups=True)._cfg.bot_username == "fern_bot"
    with caplog.at_level(logging.WARNING, LOG):
        assert build(row(bot_username=None), telegram_groups=True)._cfg.bot_username == ""
    assert lines(caplog) == ["event=group_bot_handle_missing tenant_sha=sha-f"]


# ── the registry of a process ──
live = partial(build, allow_unverified=())


async def stored(*rows):
    store = InMemoryChannelConfigStore()
    for one in rows:
        await store.upsert(one)
    return store


async def test_one_bad_row_never_stops_the_others(caplog):
    store = await stored(row(creds="{", key="a"), row("signal", key="b"), row("web", key=""),
                         row("web", tenant=" ", key="d"), row(tenant="moss", key="e"),
                         row("web", tenant="moss", key="f", enabled=False))
    with caplog.at_level(logging.WARNING, LOG):
        registry = await build_registry(store, build=live, digest=lambda tenant: "sha")
    assert registry.keys() == ["e"] and registry.get("e").tenant_id == "moss"
    assert lines(caplog) == [
        "event=channel_row_skipped provider=telegram tenant_sha=sha error=UnreadableCredentials",
        "event=channel_unknown_provider provider=signal tenant_sha=sha-f",
        "event=channel_row_skipped provider=web tenant_sha=sha error=ValueError"]


async def test_a_store_that_returns_a_disabled_row_does_not_open_it():
    class Store(InMemoryChannelConfigStore):
        async def list_all_enabled(self):
            return [row(enabled=False)]

    assert (await build_registry(Store(), build=live)).keys() == []


class Rows:
    """A store that holds whatever it was given, two rows with one key included."""

    def __init__(self, *rows):
        self.rows = list(rows)

    async def list_all_enabled(self):
        return [one for one in self.rows if one.enabled]

    async def list_channels(self, tenant_id):
        return [one for one in self.rows if one.tenant_id == tenant_id]


@pytest.mark.parametrize("second", [
    row(tenant="moss", key="shared-door"), row("web", tenant="moss", key="shared-door"),
    row(tenant="moss", creds="{", key="shared-door"), row("signal", tenant="moss", key="shared-door"),
    row("web", key="shared-door"),
], ids=["same secret", "another provider", "unreadable", "unknown provider", "same tenant"])
async def test_a_key_two_rows_claim_opens_for_neither(second, caplog):
    for rows in itertools.permutations([row(key="shared-door"), second, row("web", key="own-door")]):
        with caplog.at_level(logging.WARNING, "cogno_gateway.ingress"):
            registry = await build_registry(Rows(*rows), build=live)
        assert registry.get("shared-door") is None and registry.keys() == ["own-door"]
        assert "event=webhook_key_claimed_twice" in caplog.text and "shared-door" not in caplog.text
        caplog.clear()


async def test_a_sync_never_opens_a_shared_key_for_the_other_one():
    """While one tenant's rows are being read its door is closed, and still claimed."""
    registry, seen = ChannelRegistry(), []

    class Watched(Rows):
        down = False

        async def list_channels(self, tenant_id):
            seen.append(registry.get("shared-door"))
            await asyncio.sleep(0)
            seen.append(registry.get("shared-door"))
            if self.down:
                raise ConnectionError
            return await super().list_channels(tenant_id)

    store = Watched(row(key="shared-door"), row(tenant="moss", key="shared-door"))
    assert await sync_channel(registry, store, "moss", "telegram", build=live) is True      # nobody else yet
    assert await sync_channel(registry, store, "fern", "telegram", build=live) is False
    seen.clear()
    for tenant in ("fern", "moss", "fern"):
        assert await sync_channel(registry, store, tenant, "telegram", build=live) is False
        assert registry.get("shared-door") is None
    store.down = True
    with pytest.raises(ConnectionError):
        await sync_channel(registry, store, "fern", "telegram", build=live)
    assert registry.get("shared-door") is None and set(seen) == {None}
    store.down, store.rows[0] = False, row(key="new-door")                                 # re-keyed
    assert await sync_channel(registry, store, "fern", "telegram", build=live) is True
    assert registry.get("new-door").tenant_id == "fern"
    assert registry.get("shared-door").tenant_id == "moss"


async def test_what_is_open_depends_on_the_rows_and_not_on_how_they_arrived():
    """Random rows with few keys: started in two orders and synced one by one, the doors are the same, and a
    door is open only for the one row that claims its key."""
    draw = random.Random(7)
    doors = [f"door-{i}" for i in range(4)]
    for _ in range(40):
        places = draw.sample(list(itertools.product(("fern", "moss", "reed"), ("telegram", "web", "meta"))),
                             draw.randint(1, 6))
        rows = [row(provider, "{" if draw.random() < .2 else None, tenant=tenant,
                    key=draw.choice(doors), enabled=draw.random() < .8) for tenant, provider in places]
        started = [await build_registry(Rows(*order), build=live) for order in (rows, rows[::-1])]
        synced = ChannelRegistry()
        for one in draw.sample(rows, len(rows)):
            await sync_channel(synced, Rows(*rows), one.tenant_id, one.provider, build=live)
        for door in doors:
            holders = [one for one in rows if one.enabled and one.webhook_key == door]
            owner = holders[0].tenant_id if len(holders) == 1 and holders[0].credentials != "{" else None
            for registry in (*started, synced):
                assert getattr(registry.get(door), "tenant_id", None) == owner


def test_the_hosts_layer_goes_around_every_channel_or_the_channel_is_left_out(caplog):
    registry, layered = ChannelRegistry(), WebChannel()
    seen = []
    assert register_row(registry, row(), build=live, wrap=lambda c, t: seen.append((type(c), t)) or layered)
    assert registry.get("door-1").channel is layered and seen == [(TelegramChannel, "fern")]
    assert registry.get("door-1").provider == "telegram"

    for nothing in (row("signal", key="door-2"), row(key=""), row(key=" ")):
        assert register_row(registry, nothing, build=live) is False

    def broken(channel, tenant_id):
        raise OSError("private")

    with caplog.at_level(logging.WARNING, LOG):
        for wrap in (broken, lambda c, t: None):
            assert register_row(registry, row(key="door-2"), build=live, wrap=wrap) is False
    assert registry.keys() == ["door-1"] and "private" not in caplog.text


async def test_a_start_and_a_sync_put_the_hosts_layer_around_every_channel():
    layers = {}

    def layer(channel, tenant_id):
        layers[tenant_id] = WebChannel()
        return layers[tenant_id]

    store = await stored(row(key="fern-door"), row(tenant="moss", key="moss-door"))
    registry = await build_registry(store, build=live, wrap=layer)
    assert set(layers) == {"fern", "moss"}
    assert all(registry.get(f"{tenant}-door").channel is layers[tenant] for tenant in layers)
    started = dict(layers)
    assert await sync_channel(registry, store, "fern", "telegram", build=live, wrap=layer) is True
    assert registry.get("fern-door").channel is layers["fern"] is not started["fern"]
    assert registry.get("moss-door").channel is started["moss"]
    # with a layer that fails, neither of them opens a channel without it
    assert await sync_channel(registry, store, "fern", "telegram", build=live, wrap=lambda c, t: None) is False
    assert (await build_registry(store, build=live, wrap=lambda c, t: None)).keys() == []


async def test_the_last_layer_a_host_puts_is_the_first_a_send_meets_on_every_registration():
    """One function holds every layer. With a guard put after the ledger, a send that the guard refuses never
    reaches the ledger, for a channel that was there at the start and for one that was saved again."""
    redis = FakeRedis()
    ledger = SendLedger(redis, LedgerSettings(sent_id_s=90, sending_s=30, pause_s=200, lines_s=500, lines_max=3,
                                              line_chars=10, held_s=400, held_max=2, held_chars=12, retry_s=25),
                        canonical=lambda channel, who: who, clock=lambda: redis.now, digest=lambda value: "sha")

    class Refusing:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        async def send(self, recipient, message):
            return SendResult(ok=False, error="held")

    def layers(channel, tenant_id):
        channel = wrap_channel(channel, ledger=ledger, tenant_id=tenant_id, armed=True,
                               echoes=lambda name: name == "whatsapp").channel
        return Refusing(channel)

    store = await stored(row("whatsapp_evo", key="door-1"))
    registry = await build_registry(store, build=live, wrap=layers)
    for _ in range(2):
        channel = registry.get("door-1").channel
        assert (await channel.send("s", OutboundMessage(text="hi"))).error == "held" and redis.calls == []
        assert channel.name == "whatsapp" and channel.verify(headers=headers(), body=b"") is True
        assert await sync_channel(registry, store, "fern", "whatsapp", build=live, wrap=layers) is True


async def test_a_change_is_live_at_once():
    registry = ChannelRegistry()
    store = await stored(row(key="old"), row("web", key="web-door"), row(tenant="moss", key="moss-door"))
    sync = partial(sync_channel, registry, store, build=live)
    assert await sync("fern", "Telegram") and await sync("fern", "web") and await sync("moss", "telegram")
    await store.upsert(row(key="new"))                                    # re-keyed
    assert await sync("fern", "telegram") is True
    assert registry.get("old") is None and registry.get("new").tenant_id == "fern"
    await store.upsert(row(key="new", enabled=False))                     # disabled
    assert await sync("fern", "telegram") is False
    assert registry.get("new") is None
    assert sorted(registry.keys()) == ["moss-door", "web-door"]           # nobody else's was touched


async def test_an_enabled_row_that_did_not_open_is_remembered_until_it_does():
    store = await stored(row("web", key="web-door"), row("telegram", key=""), row("whatsapp_evo", "{", key="evo"),
                         row("signal", tenant="moss", key="signal-door"), row("telegram", tenant="reed", enabled=False))
    registry = await build_registry(store, build=live)
    assert registry.keys() == ["web-door"]
    assert registry.left_out() == [("fern", "telegram"), ("fern", "whatsapp_evo"), ("moss", "signal")]
    assert registry.for_provider("fern", "TELEGRAM") is registry.for_provider("fern", "WHATSAPP") is None
    assert registry.for_provider("fern", "SIGNAL").provider == "web"          # that row is another tenant's
    await store.upsert(row("telegram", key="tg"))                             # saved again, with a key
    assert await sync_channel(registry, store, "fern", "telegram", build=live) is True
    assert registry.left_out() == [("fern", "whatsapp_evo"), ("moss", "signal")]
    await store.upsert(row("whatsapp_evo", "{", key="evo", enabled=False))    # and the other one is disabled
    assert await sync_channel(registry, store, "fern", "whatsapp", build=live) is False
    assert registry.left_out() == [("moss", "signal")]
    assert register_row(registry, row(key="door-9"), build=live, wrap=lambda c, t: None) is False
    assert ("fern", "telegram") in registry.left_out()


async def test_a_migration_keeps_both_channels_of_the_family():
    registry = ChannelRegistry()
    store = await stored(row("whatsapp_evo", key="evo"), row("whatsapp_cloud", key="cloud"),
                         row("telegram", key="tg"))
    assert await sync_channel(registry, store, "fern", "meta", build=live) is True
    assert registry.keys() == ["evo", "cloud"]
    await store.upsert(row("whatsapp_cloud", "{", key="cloud"))              # one that cannot be built
    assert await sync_channel(registry, store, "fern", "whatsapp_evo", build=live) is True
    assert registry.keys() == ["evo"]
    await store.upsert(row("whatsapp_cloud", key="cloud", enabled=False))
    assert await sync_channel(registry, store, "fern", "whatsapp_evo", build=live) is True
    assert registry.keys() == ["evo"]


async def test_a_sync_never_opens_the_row_of_another_tenant():
    class Careless(InMemoryChannelConfigStore):
        async def list_channels(self, tenant_id):
            return [row(tenant="moss", key="moss-door"), row(tenant="fern", key="fern-door")]

    registry = ChannelRegistry()
    assert await sync_channel(registry, Careless(), "fern", "telegram", build=live) is True
    assert registry.keys() == ["fern-door"]


async def test_an_old_key_closes_even_if_the_store_does_not_answer():
    class Down(InMemoryChannelConfigStore):
        async def list_channels(self, tenant_id):
            raise ConnectionError

    registry = await build_registry(await stored(row(key="old")), build=live)
    with pytest.raises(ConnectionError):
        await sync_channel(registry, Down(), "fern", "telegram", build=live)
    assert registry.get("old") is None and not registry.syncing.locked()


async def test_an_old_key_closes_while_another_sync_is_still_reading():
    registry = await build_registry(await stored(row(key="old")), build=live)
    async with registry.syncing:
        waiting = asyncio.ensure_future(sync_channel(registry, await stored(), "fern", "telegram", build=live))
        await asyncio.sleep(0)
        assert registry.get("old") is None
    assert await waiting is False


async def test_a_reading_that_ends_while_another_waits_leaves_no_old_key_open():
    class Failing(InMemoryChannelConfigStore):
        async def list_channels(self, tenant_id):
            assert registry.get("old") is None
            raise ConnectionError

    class Slow(InMemoryChannelConfigStore):
        async def list_channels(self, tenant_id):
            await asyncio.sleep(0.01)
            return [row(key="old")]

    registry = ChannelRegistry()
    first = asyncio.ensure_future(sync_channel(registry, Slow(), "fern", "telegram", build=live))
    await asyncio.sleep(0)
    with pytest.raises(ConnectionError):
        await sync_channel(registry, Failing(), "fern", "telegram", build=live)
    assert await first is True and registry.get("old") is None


async def test_an_older_reading_is_never_registered_over_a_newer_one():
    class Slow(InMemoryChannelConfigStore):
        waits = [0.02, 0]

        async def list_channels(self, tenant_id):
            rows = await super().list_channels(tenant_id)
            await asyncio.sleep(self.waits.pop(0))
            return rows

    registry, store = ChannelRegistry(), Slow()
    await store.upsert(row(key="old"))
    first = asyncio.ensure_future(sync_channel(registry, store, "fern", "telegram", build=live))
    await asyncio.sleep(0.005)
    await store.upsert(row(key="new"))
    assert await sync_channel(registry, store, "fern", "telegram", build=live) is True
    await first
    assert registry.keys() == ["new"]


async def test_the_reference_handed_out_before_the_registry():
    ref = ChannelChangeRef()
    assert await ref("fern", "telegram") is False
    asked = []

    async def sync(tenant_id, provider):
        asked.append((tenant_id, provider))
        return 1

    ref.inner = sync
    assert await ref("fern", "telegram") is True and asked == [("fern", "telegram")]
    assert ChannelChangeRef.inner is None
