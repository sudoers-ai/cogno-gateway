"""What a log line of this package may say of an identifier and of a word somebody else chose."""

from __future__ import annotations

import re
from typing import Any, Callable, Optional

#: An identifier's digest, for a log line. The host's own, so its lines and these can be joined.
Digest = Callable[[str], str]

_WORD = re.compile(r"[a-z][a-z0-9_-]{0,39}", re.ASCII)


def digest_of(digest: Optional[Digest], value: Any) -> str:
    """``value`` as a log line may carry it: the host's digest, or ``-`` without one. A digest that
    raises, or answers nothing, is ``-`` too: a log field is never why a message is lost."""
    if digest is None or not value:
        return "-"
    try:
        return str(digest(str(value)) or "-")
    except Exception:  # noqa: BLE001 — see above
        return "-"


def word_in(value: Any, known: "frozenset[str]") -> str:
    """``value`` when it is one of ``known``, a set written in code, ``-`` when there is none and ``other``
    for anything else. What a person may have typed is written this way or not at all: a name is one plain
    word too."""
    text = str(value or "").strip().lower()
    if not text:
        return "-"
    return text if text in known else "other"


def closed_set(words: "frozenset[str]") -> "frozenset[str]":
    """``words``, each checked to be one plain word a line can carry."""
    if not isinstance(words, frozenset) or not all(isinstance(w, str) and _WORD.fullmatch(w) for w in words):
        raise ValueError("a closed set for the log is a frozenset of lower-case words of a code")
    return words


def word_of(value: Any) -> str:
    """The name a piece of CODE goes by (an adapter, a provider) when it is one plain lower-case word, ``-``
    when there is none and ``other`` for anything else: a sentence, a phone number and an e-mail never pass.
    A person's name would, so what a person may have typed goes by :func:`word_in`."""
    text = str(value or "").strip().lower()
    if not text:
        return "-"
    return text if _WORD.fullmatch(text) else "other"
