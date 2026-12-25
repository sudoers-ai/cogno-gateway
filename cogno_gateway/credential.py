"""
cogno_gateway.credential — may a request carry this credential?

An HTTP client that is given a header or an address it cannot write says so by quoting it, in its
exception and in its own trace. So the client is never given one: a credential is read HERE, before there
is a request, and one that no request can carry is refused by :class:`CredentialError`, whose whole text
is the fixed code :data:`CREDENTIAL_INVALID`.

Where the credential travels decides what is asked of it:

* :func:`header_credential` — a header (Evolution's ``apikey``, the Cloud API's ``Bearer``): printable
  ASCII, with no space at either end of the value;
* :func:`path_credential` — the path of a URL (Telegram's bot token): the characters one segment of a
  path carries as they are written, so the token on the wire is the token as written.

Neither knows what a provider's keys look like, so a wrong key that a request CAN carry is sent, and the
provider answers it.
"""

from __future__ import annotations

import re

import httpx

__all__ = ["CREDENTIAL_INVALID", "CredentialError", "header_credential", "path_credential"]

#: The text of every :class:`CredentialError`, and the ``SendResult.error`` of a send it stopped.
CREDENTIAL_INVALID = "credential_invalid"

#: A header value: printable ASCII, a space only between two other characters.
_HEADER_VALUE = re.compile(r"[\x21-\x7e](?:[\x20-\x7e]*[\x21-\x7e])?")
#: What one segment of a URL path carries unchanged (RFC 3986), an escape somebody already wrote included. A
#: space, a double quote, a ``?``, a ``#`` and all that is not ASCII are not in it. ``/test`` after the token
#: is how the Bot API addresses its test servers; no other ``/`` is part of a token.
_PATH_TOKEN = re.compile(r"(?:[A-Za-z0-9\-._~!$&'()*+,;=:@]|%[0-9A-Fa-f]{2})+(?:/test)?")


class CredentialError(httpx.LocalProtocolError):
    """The channel's credential is empty or holds a character no request can carry. Nothing was sent.

    It is an ``httpx.LocalProtocolError``, so an ``except httpx.HTTPError`` around a call reads it like any
    call that could not be made. Its text is :data:`CREDENTIAL_INVALID`, whatever it is built with."""

    def __init__(self, message: str = CREDENTIAL_INVALID) -> None:
        super().__init__(CREDENTIAL_INVALID)


def header_credential(credential: str, *, scheme: str = "") -> str:
    """The header value that carries ``credential``, after ``scheme`` and a space when there is one
    (``Bearer``). Raises :class:`CredentialError` when a header cannot carry it."""
    if isinstance(credential, str) and credential.strip():
        value = f"{scheme} {credential}" if scheme else credential
        if _HEADER_VALUE.fullmatch(value):
            return value
    raise CredentialError()


def path_credential(token: str) -> str:
    """``token``, to be written in the path of a URL. Raises :class:`CredentialError` when a path would not
    carry it as it is written."""
    if isinstance(token, str) and _PATH_TOKEN.fullmatch(token):
        return token
    raise CredentialError()
