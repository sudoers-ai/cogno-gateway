"""
cogno_gateway.telegram_webhook_sweep — point every bot back at the address that answers now.

Telegram keeps delivering to whatever URL it was last given. When a deployment's public address changes
(a tunnel that restarted, a domain that moved) every update lands on a dead one: Telegram retries,
``pending_update_count`` climbs, and what people write simply never arrives, with no error anywhere.
:class:`~cogno_gateway.telegram_provisioning.TelegramWebhookRegistrar` can put a bot right; this is the
periodic pass that notices which bots need it, the Telegram twin of the heal
:meth:`~cogno_gateway.provisioning.EvolutionWhatsAppProvisioner.status` does for WhatsApp.

**What one pass does**, per enabled Telegram channel:

1. ``getWebhookInfo``, a free READ, and compare its ``url`` with the one this deployment expects;
2. the SAME → nothing (``outcome=ok``), so a pass over a healthy deployment writes nothing;
3. different → register again through ``registrar_for(base)``, the call that connected the bot, so the
   shared secret and the update list are never spelled a second time here (a ``setWebhook`` without
   ``secret_token`` RESETS it, and the channel then rejects every delivery);
4. a token that answers **401** (revoked) is reported and SKIPPED, and so is any other failure: one bot
   never stops the others.

**It never points a bot at an address that does not answer.** Before anything is read or written the
pass asks our own front door (``health``). If it is down nothing is touched (``public_url_down``):
registering every bot on a dead address would turn a short outage into a lasting one.

**The address is asked for on every pass.** ``resolve`` returns ``(url, where_it_came_from)``, for
example :meth:`cogno_gateway.public_url.PublicUrls.resolved_url`. An address read once, when the process
started, is the dead one after it changes; and the registrar is built ON the resolved address for the
same reason.

**This WRITES to a third party.** Two processes that resolve the SAME address only read twice. Two that
resolve DIFFERENT ones take every bot from each other on every pass, so run it in one place.

**No token reaches a log line.** The Bot API puts the token in the path of every URL, so no such URL and no
text of an exception is written. A line of this module has an outcome from the closed :data:`OUTCOMES`,
the HTTP status, an exception's CLASS, and the tenant only as the digest ``fingerprint`` makes of it
(``-`` without one). When Telegram refuses an address, the registrar this pass calls writes the line it
writes on any registration, ``telegram_setwebhook_failed``, with the channel's key by its digest and the
status. Telegram's description is for whoever asks for a registration, and this pass asks for nobody: to
read why one was refused, register that channel by hand.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Iterable, Mapping, Optional, Protocol

from cogno_gateway.credential import path_credential
from cogno_gateway.failure import CALL_ERRORS, without_text
from cogno_gateway.net import build_async_client
from cogno_gateway.public_url import probe_url
from cogno_gateway.telegram_provisioning import TelegramWebhookRegistrar, telegram_webhook_url

__all__ = [
    "DEFAULT_INTERVAL_S",
    "FAILED",
    "HEALED",
    "INTERVAL_ENV",
    "OK",
    "OUTCOMES",
    "PUBLIC_URL_DOWN",
    "SKIPPED",
    "TELEGRAM_API",
    "UNAUTHORIZED",
    "EnabledChannels",
    "SweepReport",
    "http_info_reader",
    "public_url_answers",
    "registrar_on",
    "sweep_enabled",
    "sweep_interval_s",
    "sweep_once",
    "sweep_pass",
]

logger = logging.getLogger(__name__)

#: The variable that sets the cadence. ``0``, or anything not positive, turns the sweep off.
INTERVAL_ENV = "COGNO_TELEGRAM_WEBHOOK_SWEEP_SECONDS"
#: 15 minutes: a pass over a healthy deployment is one free read per bot.
DEFAULT_INTERVAL_S = 900.0

TELEGRAM_API = "https://api.telegram.org"

OK = "ok"                             # it already points here: nothing written
HEALED = "healed"                     # it pointed elsewhere and was registered again
UNAUTHORIZED = "unauthorized"         # the token answers 401: skipped, the others carry on
FAILED = "failed"                     # the read or the registration failed: skipped
SKIPPED = "skipped"                   # no token or no webhook_key on the row: nothing to compare
PUBLIC_URL_DOWN = "public_url_down"   # our own address did not answer: nothing read or written
OUTCOMES = (OK, HEALED, UNAUTHORIZED, FAILED, SKIPPED, PUBLIC_URL_DOWN)

#: ``(token) -> (http_status, webhook_url)``: ``getWebhookInfo``. :func:`http_info_reader` is the real one.
InfoReader = Callable[[str], Awaitable["tuple[int, str]"]]
#: ``(public_url) -> bool``: does our own front door answer?
HealthProbe = Callable[[str], Awaitable[bool]]
#: ``(base_url) -> registrar``: a ``TelegramWebhookRegistrar`` built ON the address of this pass.
RegistrarFor = Callable[[str], Any]
#: ``() -> (url, source)``: the address of this pass, and a word for the log on where it came from.
Resolver = Callable[[], "tuple[str, str]"]
#: ``(tenant_id) -> digest``: how a tenant is named in a log line.
Fingerprint = Callable[[str], str]


class EnabledChannels(Protocol):
    """Where the bots come from. Each row has ``provider`` (``"telegram"`` is what is swept),
    ``tenant_id``, ``webhook_key`` and ``credentials``: a mapping, or its JSON text, with ``token`` and
    ``secret``."""

    async def list_all_enabled(self) -> "Iterable[Any]":
        """Every enabled channel, of every tenant."""
        ...


def sweep_interval_s(env: "Optional[Mapping[str, str]]" = None, *, name: str = INTERVAL_ENV,
                     default: float = DEFAULT_INTERVAL_S) -> float:
    """Seconds between passes, from the variable ``name``. A value that is no number RAISES: a typo has
    two defensible readings, and guessing one would run a sweep that was meant to be off, or the
    reverse."""
    raw = (env if env is not None else os.environ).get(name)
    return default if raw is None else float(raw)


def sweep_enabled(env: "Optional[Mapping[str, str]]" = None, *, name: str = INTERVAL_ENV,
                  default: float = DEFAULT_INTERVAL_S) -> bool:
    return sweep_interval_s(env, name=name, default=default) > 0


def _credentials(raw: Any) -> dict:
    """The channel's credentials as a dict; ``{}`` on anything unreadable."""
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw or "{}")
    except (ValueError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


@dataclass
class SweepReport:
    """One pass, counted per outcome (the closed :data:`OUTCOMES`)."""

    outcomes: "dict[str, int]" = field(default_factory=lambda: {o: 0 for o in OUTCOMES})

    def add(self, outcome: str) -> None:
        self.outcomes[outcome] = self.outcomes.get(outcome, 0) + 1

    @property
    def healed(self) -> int:
        return self.outcomes.get(HEALED, 0)


def _digest(tenant_id: str, fingerprint: "Optional[Fingerprint]") -> str:
    """The tenant as a log line may name it. With no digest it is not named, never written as it is."""
    if fingerprint is None:
        return "-"
    try:
        return fingerprint(tenant_id) or "-"
    except Exception:  # noqa: BLE001 — a log line must never be why a pass stops
        return "-"


def registrar_on(base: str) -> TelegramWebhookRegistrar:
    """This package's registrar, on ``base``."""
    return TelegramWebhookRegistrar(webhook_base=base)


async def sweep_once(channels: EnabledChannels, *, public_url: str, read_info: InfoReader,
                     health: HealthProbe, registrar_for: RegistrarFor = registrar_on,
                     fingerprint: "Optional[Fingerprint]" = None) -> SweepReport:
    """One pass over every enabled Telegram channel, against ``public_url``. Never raises for one bot:
    each failure is logged and the pass goes on to the next."""
    report = SweepReport()
    base = (public_url or "").rstrip("/")
    rows = [ch for ch in await channels.list_all_enabled()
            if str(getattr(ch, "provider", "")).lower() == "telegram"]
    if not rows:
        return report
    if not base or not await health(base):
        # Pointing every bot at an address that does not answer would make the outage worse.
        report.add(PUBLIC_URL_DOWN)
        logger.warning("event=telegram_webhook_heal outcome=%s channels=%d", PUBLIC_URL_DOWN,
                       len(rows))
        return report

    def note(outcome: str, tenant_id: str, extra: str = "") -> None:
        report.add(outcome)
        level = logging.INFO if outcome in (HEALED, SKIPPED) else logging.WARNING
        logger.log(level, "event=telegram_webhook_heal outcome=%s tenant_sha=%s%s", outcome,
                   _digest(tenant_id, fingerprint), extra)

    registrar = registrar_for(base)
    for ch in rows:
        tenant_id = str(getattr(ch, "tenant_id", "") or "")
        creds = _credentials(getattr(ch, "credentials", ""))
        token, secret = str(creds.get("token", "") or ""), str(creds.get("secret", "") or "")
        key = str(getattr(ch, "webhook_key", "") or "")
        if not token or not key:
            note(SKIPPED, tenant_id)
            continue
        try:
            status, current = await read_info(token)
        except Exception as exc:  # noqa: BLE001 — one bot must not stop the rest
            note(FAILED, tenant_id, f" step=read error={type(exc).__name__}")
            continue
        if status == 401:
            note(UNAUTHORIZED, tenant_id, " status=401")
            continue
        if status != 200:
            note(FAILED, tenant_id, f" step=read status={status}")
            continue
        if current == telegram_webhook_url(base, key):
            report.add(OK)
            continue
        try:
            ok, _reason = await registrar.register(token=token, webhook_key=key, secret=secret)
        except Exception as exc:  # noqa: BLE001 — one bot must not stop the rest
            note(FAILED, tenant_id, f" step=register error={type(exc).__name__}")
            continue
        if ok:
            note(HEALED, tenant_id)
        else:
            note(FAILED, tenant_id, " step=register")
    return report


async def sweep_pass(channels: EnabledChannels, *, read_info: InfoReader, resolve: Resolver,
                     health: "Optional[HealthProbe]" = None,
                     registrar_for: RegistrarFor = registrar_on,
                     fingerprint: "Optional[Fingerprint]" = None) -> SweepReport:
    """ONE pass as a scheduler runs it: ask ``resolve`` for the address NOW (in a thread, since asking a
    tunnel agent blocks), sweep against it (:func:`sweep_once`), and log the end of the pass. ``health``
    is :func:`public_url_answers` unless another is given."""
    url, source = await asyncio.to_thread(resolve)
    report = await sweep_once(channels, public_url=url, read_info=read_info,
                              health=health or public_url_answers, registrar_for=registrar_for,
                              fingerprint=fingerprint)
    logger.info("event=telegram_webhook_sweep_swept source=%s healed=%d", source, report.healed)
    return report


def http_info_reader(*, api_base: str = "", timeout: float = 15.0, client: Any = None) -> InfoReader:
    """The real ``getWebhookInfo``: ``(status, result.url)``. ``api_base`` is Telegram's own address
    unless a test or a proxy gives another. Pass an httpx ``AsyncClient``, or none and one is built per
    call, as :class:`~cogno_gateway.telegram_provisioning.TelegramWebhookRegistrar` does."""
    base = (api_base or TELEGRAM_API).rstrip("/")

    async def _read(token: str) -> "tuple[int, str]":
        try:
            url = f"{base}/bot{path_credential(token)}/getWebhookInfo"
            if client is not None:
                resp = await client.get(url)
            else:
                async with build_async_client(timeout=timeout) as own:
                    resp = await own.get(url)
        except CALL_ERRORS as exc:
            failed = without_text(exc)               # the URL carries the token
        else:
            if resp.status_code != 200:
                return resp.status_code, ""
            data = resp.json() if resp.content else {}
            result = data.get("result") if isinstance(data, dict) else None
            return 200, str(result.get("url", "") or "") if isinstance(result, dict) else ""
        raise failed
    return _read


async def public_url_answers(public_url: str) -> bool:
    """Does our own address answer? :func:`cogno_gateway.public_url.probe_url`, where ``None`` (there
    was nothing to ask) is not an answer."""
    return await probe_url(public_url) is True
