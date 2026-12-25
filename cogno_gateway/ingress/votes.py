"""
cogno_gateway.ingress.votes — a poll vote in the poll's own words.

A vote comes back by option NAME on one provider and by option INDEX on another
(:class:`cogno_gateway.types.PollVote`). A tally counts by the exact text of the poll's options, so both are
turned into it here.

``None`` means the vote could not be read. A vote is read whole or not at all: one choice that matches no
option leaves no partial answer, never an option nobody chose, and never a zero.

An option counts once for a voter, however many times the answer names it.
"""

from __future__ import annotations

from typing import Any, Callable, Optional, Sequence

__all__ = ["canonical_vote", "canonical_vote_by_index"]

#: ``search_name(query, [(id, label), …], said="")``: the host's one way of finding something by its name.
#: Its answer is read by attribute: ``outcome`` (``"sure"`` when it is that one) and ``chosen`` (with ``id``).
SearchName = Callable[..., Any]


def _named(options: "Sequence[str]", name: str, search_name: SearchName) -> "Optional[str]":
    """The option the host's search is sure of. One that fails, or answers with an id it was not given, has
    not found anything."""
    entries = {str(i): option for i, option in enumerate(options)}
    try:
        found = search_name(name, list(entries.items()), said="")
        return entries.get(found.chosen.id) if found.outcome == "sure" else None
    except Exception:  # noqa: BLE001 — a vote nobody could read, not one for some option
        return None


def canonical_vote(options: "Sequence[str]", selected: "Optional[Sequence[str]]", *,
                   search_name: "Optional[SearchName]" = None) -> "Optional[tuple[str, ...]]":
    """The chosen option names as the poll wrote them, or ``None`` for a vote that cannot be read.

    A name that is an option to the letter is that option. A provider may change its case or the spaces
    around it, and what still counts as the same name is the host's rule: ``search_name`` is asked, and only
    a ``"sure"`` answer is taken. Without it only the exact name counts. Of two options that differ by case or
    spaces, the one written to the letter is the vote, and ``search_name`` is not asked."""
    if selected is None:
        return None
    chosen: "list[str]" = []
    for name in selected:
        if not isinstance(name, str):
            return None
        option = name if name in options else None
        if option is None and search_name is not None:
            option = _named(options, name, search_name)
        if option is None:
            return None
        chosen.append(option)
    return tuple(dict.fromkeys(chosen)) or None


def canonical_vote_by_index(options: "Sequence[str]",
                            option_ids: "Optional[Sequence[int]]") -> "Optional[tuple[str, ...]]":
    """The chosen option indices, from zero, as the poll's option texts, or ``None`` for a vote that cannot
    be read. An index outside the poll is one of those, and a negative one is outside it: ``options[-1]``
    would be an option the voter did not pick."""
    if option_ids is None:
        return None
    chosen: "list[str]" = []
    for index in option_ids:
        if type(index) is not int or not 0 <= index < len(options):
            return None
        chosen.append(options[index])
    return tuple(dict.fromkeys(chosen)) or None
