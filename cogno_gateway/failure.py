"""
cogno_gateway.failure — what a failed provider call is allowed to say.

An exception of the HTTP client may quote the request it is about: its URL, or the whole value of a
header. The request carries the channel's credential, so the TEXT of such an exception is never a log
value, never part of a message this package raises and never a field it returns. What a failure says
instead is the exception's CLASS and, when the provider answered, the HTTP STATUS.

An exception also KEEPS the one that was being handled when it was raised (``__context__``), printed or
not. So the replacement is raised after the ``except`` block has ended, never inside it.

The one definition for every adapter and provisioner:

* :data:`CALL_ERRORS` — what a provider call can raise when it could not be made or was refused;
* :func:`failure_status` — the ``status=`` of a log line, beside ``error=<class>``;
* :func:`failure_detail` — ``SendResult.error``;
* :func:`without_text` — the same failure to RAISE, for a call whose contract is to raise;
* :func:`redact_token` — Telegram's own words, with the bot token masked;
* :func:`key_sha` — a webhook key, or an address with one in it, in a log line.

A key is not masked out of a text here, with one exception. Masking has to know every form the key can
take, and a form nobody thought of passes. The exception is Telegram, whose own wording ("chat not
found") is worth having: a caller that passes ``token=`` gets the provider's words with the token masked,
by its value and by its place in a Bot API address.
"""

from __future__ import annotations

import hashlib
import html
import json
import re
from typing import Any
from urllib.parse import unquote

import httpx

from cogno_gateway.credential import CredentialError
from cogno_gateway.net import is_family_walk

#: Everything a provider call raises when it could not be made, or was answered with an error. The
#: first is httpx's whole family. The other two are not in it: a URL the client cannot read, and a
#: value (a header, a body) that cannot be encoded.
CALL_ERRORS = (httpx.HTTPError, httpx.InvalidURL, UnicodeEncodeError)

#: The attributes a replacement keeps (:func:`without_text`): the answer, and the request it is about.
_KEPT = ("response", "request", "_request")

#: What a Telegram bot token becomes wherever a text that may hold it is reported. The token sits in
#: the PATH of every Bot API URL (``/bot<TOKEN>/sendMessage``), so masking the value turns that segment
#: into ``/bot[token]/`` and leaves the rest of the text readable.
TOKEN_MASK = "[token]"

#: Where a bot token stands in a Bot API address, whatever it is made of: after ``/bot``, up to the next
#: ``/``. A space inside it is part of it only when the name of a method follows, or the words after an
#: address would go too. The ``/`` may itself be percent-encoded.
_TOKEN_PLACE = re.compile(
    r"((?:/|%(?:25){0,3}2F)bot)(?:[^/]{1,512}(?=/(?:get|set|send|delete)[a-z])|[^/\s]+)", re.IGNORECASE)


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
    address-family walk names the families it tried (``cogno_gateway.net``), and a credential no request
    can carry is ``credential_invalid`` (``cogno_gateway.credential``).

    With ``token`` (Telegram) the provider's own words take the place of the class: its
    ``description``, or the body when that is not JSON, or the message of a transport error, each with
    the token masked by :func:`redact_token`. An answer with nothing in it still reads as above."""
    status = failure_status(exc)
    words = redact_token(_provider_words(exc), token) if token else _own_words(exc)
    detail = words or type(exc).__name__
    return detail if status == "none" else f"{status} {detail}"


def without_text(exc: Exception) -> Exception:
    """The same failure, to raise in place of ``exc``, once the handler has ended::

        except CALL_ERRORS as exc:
            failed = without_text(exc)
        raise failed

    Same class, same ``response`` and ``request``, so a caller's ``except httpx.HTTPError`` and its
    ``exc.response.status_code`` read what they read before; the message is :func:`failure_detail`.
    WHERE it is raised is part of the use. Inside the ``except`` it would keep the original exception, and
    the lower-level one that came from, as its ``__context__``; ``from None`` only stops them being
    printed.

    A value that could not be encoded becomes an ``httpx.LocalProtocolError`` that names it: that
    exception holds the whole value in its arguments, and the request was never written, which is what
    ``LocalProtocolError`` says.

    Of the attributes only those two are kept: another one may hold what the message held. A class that
    cannot be made without its arguments, or that writes its own message out of something else, is a
    ``RuntimeError`` with the same words."""
    if isinstance(exc, UnicodeEncodeError):
        return httpx.LocalProtocolError(type(exc).__name__)
    detail = failure_detail(exc)
    try:
        clean = type(exc).__new__(type(exc))
        clean.args = (detail,)
        clean.__dict__.update({k: v for k, v in vars(exc).items() if k in _KEPT})
        if str(clean).strip("'\"") == detail:
            return clean
    except Exception:  # noqa: BLE001 — see the last paragraph above
        pass
    return RuntimeError(detail)


def key_sha(secret: object) -> str:
    """A webhook key, or an address with one in it, as a log line may name it: the first 12 hexadecimal digits
    of its SHA-256, and ``-`` when it is blank. Two lines about one key match, and who holds the key finds
    them; who reads them does not get the key. It takes anything and never raises for what it is given: a log
    field is never why a call fails."""
    text = str(secret or "")
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:12] if text else "-"


def redact_token(text: str, token: str) -> str:
    """``text`` with the bot ``token`` replaced by ``[token]``, by two rules that do not lean on each other.

    By its VALUE, wherever it is: each character as written, percent-encoded (once or more), or escaped the
    way JSON and HTML do; and as it reads with its own escapes undone. By its PLACE, whatever it looks like: what stands between ``/bot`` and the next
    ``/``. The match ignores case, so it can only mask more, never less. It never raises, whatever
    characters the token holds. An empty ``token`` leaves the second rule."""
    for value in dict.fromkeys((token, unquote(token))) if token else ():
        text = re.sub("".join(map(_spellings, value)), TOKEN_MASK, text, flags=re.IGNORECASE)
    return _TOKEN_PLACE.sub(rf"\g<1>{TOKEN_MASK}", text)


def _spellings(char: str) -> str:
    """The pattern of one character of a token, in each way a text that repeats an address may write it.
    A surrogate that is alone has no UTF-8 form, and is given the one it would have."""
    encoded = "".join(f"%(?:25){{0,3}}{byte:02X}" for byte in char.encode("utf-8", "surrogatepass"))
    forms = {char, json.dumps(char)[1:-1], html.escape(char)}
    blank = [r"\s", r"\+", "&nbsp;"] if char.isspace() else []
    return f"(?:{'|'.join([*map(re.escape, sorted(forms, key=len, reverse=True)), encoded, *blank])})"


def _own_words(exc: BaseException) -> str:
    """The message of ``exc`` when this package wrote it (the address-family walk, a credential refused
    before there was a request), else ``""``."""
    text = str(exc)
    return text if isinstance(exc, CredentialError) or is_family_walk(text) else ""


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
