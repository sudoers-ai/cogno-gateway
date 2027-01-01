"""
cogno_gateway.telegram_provisioning — registering a Telegram bot's webhook.

The Telegram twin of :mod:`cogno_gateway.provisioning`, and it closes a hole this library
declared by omission: :class:`~cogno_gateway.telegram.TelegramChannel` VERIFIES
``X-Telegram-Bot-Api-Secret-Token`` on every delivery (fail-closed in production), and nothing
here ever told Telegram to *send* one. Verification without registration is half a lifecycle:
the application that pairs a bot from its own admin surface got a channel born with no webhook
and no secret, and the only writer in existence was an operator shell script — so "which
features work" depended on which writer ran last, and a UI reading a "registered" field nobody
set showed green over nothing.

Same division of labour as the WhatsApp half. ``TelegramChannel`` talks to a bot that is already
delivering; this brings the delivery into existence:

* :meth:`TelegramWebhookRegistrar.register` — ``setWebhook``: point the bot at the caller's
  public URL and hand Telegram the shared secret it must replay on every delivery.
* :meth:`TelegramWebhookRegistrar.unregister` — ``deleteWebhook``: the other half, so a channel
  switched off stops the provider instead of only stopping ourselves.
* :meth:`TelegramWebhookRegistrar.bot_username` — ``getMe``: the ``@handle``, which is what tells
  a human WHICH bot is connected.

It is transport, and only transport. ``webhook_key`` is an opaque string the caller chooses and
this module only ever renders into a URL; what it means (a tenant, a workspace, one bot) is the
application's decision. Errors come back as ``(ok, description)`` with Telegram's own wording —
an admin click must surface the reason, never 500 and never claim success. Whatever answered may
repeat the address it was asked at, and the bot token is in that address, so the wording is given
with the token masked (:func:`cogno_gateway.failure.redact_token`). That is for the caller: a log line has
the status, and the webhook key by its digest. A token no address can carry is
``credential_invalid``, and nothing is sent (:mod:`cogno_gateway.credential`).

:class:`NullTelegramRegistrar` is the explicit no-op for an assembly with no public URL: every
call reports WHY instead of silently reporting success, which is the failure mode a plain
``None`` produces at the call site.

**The outbound client is built by** :func:`cogno_gateway.net.build_async_client`, like every
other adapter here, and that is the ONE line of this module that is not the code that arrived.
The version written outside this library reached for ``httpx.AsyncClient`` directly, which is
correct anywhere else and wrong here: it would take neither the split connect/read budgets nor
the address-family walk, and a reply once failed to leave a box because a connection completed
the TCP handshake over IPv6 and then never completed the TLS one. ``api.telegram.org`` is exactly
that kind of call. ``test_every_adapter_reaches_the_provider_through_the_one_constructor`` is
the guard that says so, mechanically, over every module in this package — it is what caught the
verbatim import, and exempting it would have been the wrong repair.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from cogno_gateway.credential import CREDENTIAL_INVALID, CredentialError, path_credential
from cogno_gateway.failure import key_sha, redact_token
from cogno_gateway.net import build_async_client

logger = logging.getLogger(__name__)

# The update types the webhook subscribes to — the ONE definition, for the same reason
# ``EVOLUTION_WEBHOOK_EVENTS`` is one: ``setWebhook`` REPLACES the record, so a deployment with a
# second writer in another language (the operator script that re-points webhooks after a tunnel
# rotation is the usual one) silently changes which features work whenever the two lists drift.
# Import this rather than re-typing the list.
#
# ``my_chat_member`` (0.1.6) is the one event that tells a host the bot was REMOVED from a group
# (a kicked bot receives no service message there). A bot registered before 0.1.6 keeps the old
# list until its webhook is registered again; joins still reach it as a service message.
#
# ``poll_answer`` (0.1.16) carries a vote on a non-anonymous poll this bot sent; Telegram never
# delivers it unless the webhook subscribes to it, so a bot registered before 0.1.16 reads no votes
# until its webhook is registered again (the host's live poll results depend on the re-registration).
#
# ``chat_member`` (0.1.28) carries ANOTHER member's status change — the one shape that reports a join
# by INVITE LINK (no service message is posted for one) → ``MessageKind.GROUP_JOIN``. Telegram sends
# it only to a bot that is an ADMINISTRATOR of the room, and only once the webhook subscribes to it,
# so a bot registered before 0.1.28 sees no invite-link joins until its webhook is registered again
# (an add BY A MEMBER still arrives as a ``new_chat_members`` service message regardless).
_ALLOWED_UPDATES = ["message", "edited_message", "callback_query", "message_reaction",
                    "my_chat_member", "chat_member", "poll_answer"]


def telegram_webhook_url(webhook_base: str, webhook_key: str) -> str:
    """Where Telegram delivers the updates of the channel ``webhook_key``. One definition for the
    registrar that writes it and the sweep that compares it (:mod:`cogno_gateway.telegram_webhook_sweep`):
    two spellings would make every pass find every bot stale."""
    return f"{webhook_base.rstrip('/')}/webhook/{webhook_key}"


def reads_all_of(data: Any) -> "Optional[bool]":
    """``result.can_read_all_group_messages`` of a ``getMe`` answer, only when it is a JSON
    boolean of an ``ok`` answer; ``None`` for anything else (an error, the field absent, a
    string). One reading for the registrar and the channel."""
    if not isinstance(data, dict) or data.get("ok") is not True:
        return None
    value = (data.get("result") or {}).get("can_read_all_group_messages") \
        if isinstance(data.get("result"), dict) else None
    return value if isinstance(value, bool) else None


def _outcome(resp: Any, token: str) -> "tuple[bool, str]":
    """``(ok, description)`` of an answer: ``""`` when it said yes, else its own words with ``token``
    masked, or the status when it had none."""
    data = resp.json() if resp.status_code < 500 else {}
    if data.get("ok"):
        return True, ""
    return False, redact_token(str(data.get("description", "") or f"HTTP {resp.status_code}"), token)


def _not_made(method: str, exc: Exception) -> str:
    """The reason a call gave no answer that could be read: the exception's class, never its text."""
    if isinstance(exc, CredentialError):
        return CREDENTIAL_INVALID
    return f"{method} request failed: {type(exc).__name__}"


class TelegramWebhookRegistrar:
    """Registers a bot's webhook back at the caller's own public URL, with the shared secret
    Telegram replays as ``X-Telegram-Bot-Api-Secret-Token`` — the exact header
    :meth:`cogno_gateway.telegram.TelegramChannel.verify` checks.

    ``webhook_base`` is the public base URL the CALLER serves; ``api_base`` exists so a test (or
    a proxy) can point the calls somewhere else. Pass an httpx ``AsyncClient`` or none → one is
    built per call.
    """

    def __init__(self, *, webhook_base: str, client: "Any" = None, timeout: float = 15.0,
                 api_base: str = "https://api.telegram.org") -> None:
        self._webhook_base = webhook_base.rstrip("/")
        self._client = client
        self._timeout = timeout
        self._api_base = api_base.rstrip("/")

    async def register(self, *, token: str, webhook_key: str, secret: str) -> "tuple[bool, str]":
        """``(ok, description)`` — ``description`` is Telegram's own wording on failure, with the bot
        token masked."""
        if not self._webhook_base:
            return False, "no public URL configured (COGNO_PUBLIC_URL)"
        if not token:
            return False, "bot token missing from the channel credentials"
        if not webhook_key:
            return False, "channel has no webhook_key"
        payload: dict = {"url": telegram_webhook_url(self._webhook_base, webhook_key),
                         "allowed_updates": _ALLOWED_UPDATES}
        if secret:
            payload["secret_token"] = secret
        try:
            resp = await self._post(self._method(token, "setWebhook"), payload)
            ok, desc = _outcome(resp, token)
            if not ok:
                logger.warning("event=telegram_setwebhook_failed key_sha=%s status=%d",
                               key_sha(webhook_key), resp.status_code)
            return ok, desc
        except Exception as exc:  # noqa: BLE001 — an admin click must see the reason
            logger.warning("event=telegram_setwebhook_error key_sha=%s error=%s",
                           key_sha(webhook_key), type(exc).__name__)
            return False, _not_made("setWebhook", exc)

    async def unregister(self, *, token: str, drop_pending: bool = True) -> "tuple[bool, str]":
        """``deleteWebhook`` — the other half of the lifecycle.

        Turning a channel off (or deleting it) only ever changed OUR side: the row goes away,
        the caller stops serving that key, and Telegram keeps delivering to a URL that now
        404s. Telegram treats that as a failed delivery, so the update sits in its queue and
        is retried — ``pending_update_count`` climbs, ``getWebhookInfo`` shows a permanent
        ``last_error`` (noise in exactly the place you look when diagnosing), and re-enabling
        the channel later replays the whole backlog at once. Tell the provider to stop.

        ``drop_pending`` decides what happens to the queue Telegram already holds. It keeps
        undelivered updates **for up to 24 hours** (Bot API: "they will not be kept longer
        than 24 hours"), so the two choices are a real trade-off and neither is free:

        * ``True`` — the backlog is discarded now. A contact who wrote during a two-minute
          maintenance window loses that message silently.
        * ``False`` — the backlog survives and is replayed when a webhook is set again. A
          channel that was off for twenty hours then answers a day-old "can you book me for
          tomorrow at 9?" as if it had just arrived.

        Nothing at this layer can tell "brief maintenance" from "off for good" — an inactive
        flag is the same signal for both — so the caller decides. Deleting a channel is the one
        unambiguous case: nobody will ever consume that queue.
        """
        if not token:
            return False, "bot token missing from the channel credentials"
        try:
            resp = await self._post(self._method(token, "deleteWebhook"),
                                    {"drop_pending_updates": drop_pending})
            ok, desc = _outcome(resp, token)
            if not ok:
                logger.warning("event=telegram_deletewebhook_failed status=%d", resp.status_code)
            return ok, desc
        except Exception as exc:  # noqa: BLE001 — an admin click must see the reason
            logger.warning("event=telegram_deletewebhook_error error=%s", type(exc).__name__)
            return False, _not_made("deleteWebhook", exc)

    async def bot_username(self, *, token: str) -> str:
        """The bot's ``@handle`` via ``getMe``, or ``""``.

        A panel that lists channels has always wanted this field, and a code comment claiming it
        was "set at activation from getMe" outlived the call that would have set it — so it was
        empty for every channel the application created. It is what tells a human WHICH bot is
        connected (and what they hand to a customer to start a conversation), so an empty one
        makes the panel unreadable once more than one bot has ever been configured.

        Best-effort by design: this is a label. A failure here must never fail the activation
        that registered a working webhook.
        """
        if not token:
            return ""
        try:
            resp = await self._get(self._method(token, "getMe"))
            data = resp.json() if resp.status_code < 500 else {}
            if not data.get("ok"):
                return ""
            username = str((data.get("result") or {}).get("username", "") or "")
            return f"@{username}" if username else ""
        except Exception as exc:  # noqa: BLE001 — a label is never worth failing the call
            logger.warning("event=telegram_getme_failed error=%s", type(exc).__name__)
            return ""

    async def reads_all_group_messages(self, *, token: str) -> "Optional[bool]":
        """Does the bot read EVERY message of a group? ``getMe``'s ``can_read_all_group_messages``
        (0.1.6): ``False`` is BotFather's privacy mode ON, ``True`` is it off, and ``None`` is
        UNKNOWN — no token, a failed call, an answer without the field. Never a guess: with
        privacy on, Telegram delivers to the bot only commands addressed to it, replies to it and
        service messages, so a host that serves @mentions needs to SAY it cannot; and a host that
        could not ask must not say either."""
        if not token:
            return None
        try:
            resp = await self._get(self._method(token, "getMe"))
            return reads_all_of(resp.json() if resp.status_code < 500 else {})
        except Exception as exc:  # noqa: BLE001 — unknown, never a failure of the caller
            logger.warning("event=telegram_getme_failed error=%s", type(exc).__name__)
            return None

    def _method(self, token: str, name: str) -> str:
        """The address of a Bot API method. Raises ``CredentialError`` when a URL cannot carry the token."""
        return f"{self._api_base}/bot{path_credential(token)}/{name}"

    async def _get(self, url: str) -> "Any":
        if self._client is not None:
            return await self._client.get(url)
        async with build_async_client(timeout=self._timeout) as client:
            return await client.get(url)

    async def _post(self, url: str, payload: dict) -> "Any":
        if self._client is not None:
            return await self._client.post(url, json=payload)
        async with build_async_client(timeout=self._timeout) as client:
            return await client.post(url, json=payload)


class NullTelegramRegistrar:
    """Explicit no-op for assemblies without a public URL: every call reports the reason
    instead of silently claiming success."""

    async def register(self, *, token: str, webhook_key: str, secret: str) -> "tuple[bool, str]":
        return False, "no public URL configured (COGNO_PUBLIC_URL)"

    async def bot_username(self, *, token: str) -> str:
        return ""

    async def reads_all_group_messages(self, *, token: str) -> "Optional[bool]":
        return None     # nothing was asked: unknown, never "privacy on"

    async def unregister(self, *, token: str, drop_pending: bool = True) -> "tuple[bool, str]":
        # Unlike register, this one needs no public URL — but an assembly with no registrar
        # never registered anything either, so there is nothing to take down.
        return False, "no public URL configured (COGNO_PUBLIC_URL)"


def build_telegram_registrar(env: "Optional[dict[str, str]]" = None) -> "Any":
    """A registrar when a public URL is configured, else the explicit null.

    The boot helper, so an assembly does not have to re-derive the same two-line rule: with a
    public URL, register for real; without one, hand back something that says WHY on every call
    rather than a ``None`` the call site has to remember to branch on.

    ``COGNO_PUBLIC_URL`` / ``COGNO_BASE_URL`` are read from the process environment by default,
    the same family namespace :data:`cogno_gateway.net.FAMILY_ENV` uses; ``env`` is the seam for
    an application that keeps its configuration somewhere else, and for tests.
    """
    import os
    src = env if env is not None else os.environ
    base = (src.get("COGNO_PUBLIC_URL") or src.get("COGNO_BASE_URL") or "").strip()
    if base:
        return TelegramWebhookRegistrar(webhook_base=base)
    return NullTelegramRegistrar()
