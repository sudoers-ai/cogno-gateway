"""
cogno_gateway.relay.wording — every sentence the human relay says, chosen by the host.

The relay decides WHEN something is said and to whom; what is said is the host's, in the languages its
people speak. :class:`Wording` takes one function, ``text(key, lang, **fields)``, and checks at
construction that it has a sentence for every key of :data:`TEXT_FIELDS`, so a missing one is found when
the process starts and not in the middle of a conversation. :func:`english_texts` is a plain set, in
English, to start from or to test with. What it tells a contact about a person is what the relay did (they
were told) and never what that person will do: nobody here knows whether they will answer, or when.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Mapping, Optional

__all__ = ["TEXT_FIELDS", "Wording", "english_texts"]

#: Every key, and the fields its sentence may use. ``client`` is the name of the contact, ``assistant`` the
#: name of the agent that answers when no person does, ``text`` what somebody wrote, ``n``/``i`` a number.
TEXT_FIELDS: "dict[str, tuple[str, ...]]" = {
    # A conversation goes to a person.
    "opening": ("client",),
    "opening_client": (),
    "queued_agent": ("client", "n"),
    "queued_client": (),
    "recent_header": ("recent",),
    "promoted": ("client",),
    "promoted_client": (),
    # While it lasts.
    "client_line": ("client", "text"),
    "first_relayed": ("client",),
    "reminder": ("client",),
    "bad_command": (),
    "history_empty": ("client",),
    "history_unavailable": (),
    "history_header": ("client", "n"),
    "history_turn_user": ("i", "client", "text"),
    "history_turn_ai": ("text",),
    # It ends. The ``_paused`` ones promise nothing, because nobody answers next.
    "finished_agent": ("client",),
    "finished_client": ("assistant",),
    "finished_client_paused": (),
    "idle_agent": ("client",),
    "idle_client": ("assistant",),
    "queue_expired_client": ("assistant",),
    "queue_expired_client_paused": (),
}

_ENGLISH: "dict[str, str]" = {
    "opening": ("{client} wants to talk to a person.\nWhat you write here now goes to {client}.\n"
                "When you are done, write: finish"),
    "opening_client": "I let a person know that you want to talk. What you write here now goes to them.",
    "queued_agent": "{client} is waiting for you (in line: {n}). Write \"finish\" to call the next one.",
    "queued_client": ("Everybody is busy at the moment. I let a person know that you are waiting, and what you "
                      "write here is kept for them."),
    "recent_header": "What was said before:\n{recent}",
    "promoted": ("Next in line: {client}.\nWhat you write here now goes to {client}.\n"
                 "When you are done, write: finish"),
    "promoted_client": "It is your turn. I let a person know, and what you write here now goes to them.",
    "client_line": "{client}: {text}",
    "first_relayed": "Sent to {client}. Write \"finish\" when you are done.",
    "reminder": "You are still talking to {client}. Write \"finish\" if you are done.",
    "bad_command": "That was not sent. To end the conversation, write: finish",
    "history_empty": "There is no earlier conversation with {client}.",
    "history_unavailable": "The earlier conversation cannot be read at the moment.",
    "history_header": "The last conversation with {client} ({n}):\n",
    "history_turn_user": "{i}. {client}: {text}",
    "history_turn_ai": "   agent: {text}",
    "finished_agent": "The conversation with {client} has ended.",
    "finished_client": "This conversation with a person has ended. {assistant} answers you from here on.",
    "finished_client_paused": "This conversation with a person has ended.",
    "idle_agent": "The conversation with {client} ended because nobody wrote.",
    "idle_client": "The conversation with a person ended because nobody wrote. {assistant} is here.",
    "queue_expired_client": "Everybody is still busy. {assistant} stays with you, and you can ask again.",
    "queue_expired_client_paused": "Nobody could answer you, and your request has ended.",
}


def english_texts(key: str, lang: str = "en", **fields: object) -> str:
    """The sentence ``key`` in English, whatever ``lang`` says."""
    return _ENGLISH[key].format(**fields)


@dataclass(frozen=True)
class Wording:
    """What the relay says and in which language when nobody knows it.

    ``text(key, lang, **fields)`` answers a sentence, with the fields of :data:`TEXT_FIELDS`. ``assistants``
    is what the agent is called, per language, when the company gave it no name; it must have
    ``fallback_lang``."""

    text: Callable[..., str]
    fallback_lang: str = "en"
    assistants: "Mapping[str, str]" = field(default_factory=lambda: {"en": "The assistant"})

    def __post_init__(self) -> None:
        if not str(self.assistants.get(self.fallback_lang) or "").strip():
            raise ValueError("the fallback language needs a name for the assistant")
        for key, names in TEXT_FIELDS.items():
            said, error = "", ""
            try:
                said = self.text(key, self.fallback_lang, **{n: 1 if n in ("n", "i") else "x" for n in names})
            except Exception as exc:  # noqa: BLE001 — whatever is wrong with it, it is this key's
                error = type(exc).__name__
            if error:
                raise ValueError(f"no usable sentence for {key!r} ({error})")
            if not isinstance(said, str) or not said.strip():
                raise ValueError(f"the sentence for {key!r} is empty")

    def say(self, key: str, lang: str, **fields: object) -> str:
        """The sentence ``key`` in ``lang``, or in the fallback language when ``text`` has none there. A
        translation that is missing never stops a message in the middle of a conversation."""
        try:
            said = self.text(key, lang or self.fallback_lang, **fields)
        except Exception:  # noqa: BLE001 — see above; the fallback was checked at construction
            said = ""
        if isinstance(said, str) and said.strip():
            return said
        return self.text(key, self.fallback_lang, **fields)

    async def language(self, getter: "Optional[Callable[[], Awaitable[str]]]") -> str:
        """The language ``getter`` answers; the fallback one without a getter, on a blank answer or on an
        error. Not knowing it never stops a message."""
        if getter is None:
            return self.fallback_lang
        try:
            return (await getter()) or self.fallback_lang
        except Exception:  # noqa: BLE001 — see above
            return self.fallback_lang

    async def assistant(self, getter: "Optional[Callable[[], Awaitable[Any]]]", lang: str) -> str:
        """What the agent is called, by the same rule."""
        default = self.assistants.get(lang) or self.assistants[self.fallback_lang]
        if getter is None:
            return default
        try:
            return (await getter()) or default
        except Exception:  # noqa: BLE001 — see above
            return default
