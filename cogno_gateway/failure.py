"""
cogno_gateway.failure — what a failed provider call is allowed to say.

An exception of the HTTP client may quote the request it is about: its URL, or the whole value of a
header. The request carries the channel's credential, so the TEXT of such an exception is never a log
value, never part of a message this package raises and never a field it returns. What a failure says
instead is the exception's CLASS and, when the provider answered, the HTTP STATUS.

The one definition for every adapter and provisioner:

* :data:`CALL_ERRORS` — what a provider call can raise when it could not be made or was refused;
* :func:`failure_status` — the ``status=`` of a log line, beside ``error=<class>``;
* :func:`failure_detail` — ``SendResult.error``;
* :func:`without_text` — the same failure to RAISE, for a call whose contract is to raise.

A key is not masked out of a text here, with one exception. Masking has to know every form the key can
take (as written, percent-encoded, escaped by a ``repr``, cut at a line break), and a form nobody
thought of passes. The exception is Telegram, whose own wording ("chat not found") is worth having and
whose token has a known alphabet: a caller that passes ``token=`` gets the provider's words with it
masked.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

import httpx

from cogno_gateway.net import is_family_walk

#: Everything a provider call raises when it could not be made, or was answered with an error. The
#: first is httpx's whole family. The other two are not in it: a URL the client cannot read, and a
#: value (a header, a body) that cannot be encoded.
CALL_ERRORS = (httpx.HTTPError, httpx.InvalidURL, UnicodeEncodeError)

#: What a Telegram bot token becomes wherever a text that may hold it is reported. The token sits in
#: the PATH of every Bot API URL (``/bot<TOKEN>/sendMessage``), so masking the value turns that segment
#: into ``/bot[token]/`` and leaves the rest of the text readable.
TOKEN_MASK = "[token]"


def failure_status(exc: BaseException) -> str:
    """The HTTP status of a failed call, for a log line: ``none`` when no answer came back. Only an
    integer is a status; whatever else an exception carries under that name is not repeated."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return str(status) if isinstance(status, int) and not isinstance(status, bool) else "none"


def failure_detail(exc: BaseException, *, token: str = "") -> str:
    """The reason a call failed, for ``SendResult.error``. Never empty, never the credential.

    ``<status> <ExceptionClass>`` when the provider answered (``502 HTTPStatusError``), the class alone
    when it did not (``ReadTimeout`` says the request went out and no answer came back, ``ConnectError``
    says it never left). The one text of an exception that is kept is this package's own: the
    address-family walk names the families it tried (``cogno_gateway.net``).

    With ``token`` (Telegram) the provider's own words take the place of the class: its
    ``description``, or the body when that is not JSON, or the message of a transport error, each with
    the token masked by :func:`redact_token`. An answer with nothing in it still reads as above."""
    status = failure_status(exc)
    words = redact_token(_provider_words(exc), token) if token else _own_words(exc)
    detail = words or type(exc).__name__
    return detail if status == "none" else f"{status} {detail}"


def without_text(exc: Exception) -> Exception:
    """The same failure, to raise in place of ``exc``: ``raise without_text(exc) from None``.

    Same class, same ``response`` and ``request``, so a caller's ``except httpx.HTTPError`` and its
    ``exc.response.status_code`` read what they read before; the message is :func:`failure_detail`.
    ``from None`` is part of the use: the original exception, and the lower-level one it came from,
    would otherwise be printed with a traceback.

    A value that could not be encoded becomes an ``httpx.LocalProtocolError`` that names it: that
    exception holds the whole value in its arguments, and the request was never written, which is what
    ``LocalProtocolError`` says."""
    if isinstance(exc, UnicodeEncodeError):
        return httpx.LocalProtocolError(type(exc).__name__)
    clean = type(exc).__new__(type(exc))
    clean.args = (failure_detail(exc),)
    clean.__dict__.update({k: v for k, v in vars(exc).items() if k != "__notes__"})
    return clean


def redact_token(text: str, token: str) -> str:
    """``text`` with every occurrence of ``token`` replaced by ``[token]``: as written, and
    percent-encoded. A Telegram token has one character a URL escapes, the ``:``, and a proxy that
    echoes the path may write it ``%3A`` or ``%3a``. The match ignores case, so it can only mask
    more, never less. An empty ``token`` masks nothing; the constructor refuses one."""
    if not token:
        return text
    forms = sorted({token, quote(token, safe="")}, key=len, reverse=True)
    return re.sub("|".join(re.escape(f) for f in forms), TOKEN_MASK, text, flags=re.IGNORECASE)


def _own_words(exc: BaseException) -> str:
    """The message of ``exc`` when this package wrote it (the address-family walk), else ``""``."""
    text = str(exc)
    return text if is_family_walk(text) else ""


def _provider_words(exc: BaseException) -> str:
    """What the provider said about a failed call, NOT masked: ``failure_detail`` masks it.

    On a non-2xx, ``raise_for_status`` raises ``HTTPStatusError`` whose ``response`` body carries
    Telegram's ``{"ok": false, "description": "..."}`` (e.g. "chat not found", "can't parse
    entities …"); a body that is not JSON is taken as its text. An answer with NO body (a redirect, a
    proxy's 5xx) has nothing of Telegram's to say, and the exception's own text does not stand in for
    it: httpx writes the request URL there, and the token is in that URL.

    Transport errors have no response, and (measured) usually no message either: httpx maps httpcore's
    timeout to ``ReadTimeout(str(inner))`` and that inner exception is a bare ``TimeoutError``. A
    message that is not empty is kept: the address-family walk names the families it tried there. Only
    httpx's own family has a message worth repeating; the other two go by their class."""
    response: Any = getattr(exc, "response", None)
    if response is None:
        return str(exc) if isinstance(exc, httpx.HTTPError) else ""
    try:
        said = response.json().get("description")
    except Exception:  # noqa: BLE001 — non-JSON body → use raw text
        said = None
    return str(said or (response.text or "").strip())
