"""
cogno_gateway.rooms.mentions — who a message to a room may @-mention, where the mark goes, and what the
bot's own mention reads as.

Two rules about marking somebody, and they are why this is a module and not a line at each send:

* **WHO is one function**, :func:`allowed`: the author of the turn, or people a team member NAMED in a
  send of their own; always members of THAT room; never everyone. Only the ceiling is per send.
* **The mark is the channel's own** :meth:`~cogno_gateway.ports.Channel.mention_token`, never an ``@``
  written by hand, and never the model's: this places it, deterministically, or places nothing.

Three ways to place one: :func:`lead_with` (a reply, at its start, or in the place of the name it already
opens with), :func:`as_vocative` (a text of the host that opens with the name) and :func:`place_named` (a
notice, where the name was written). Each returns the text to send AND the
:class:`~cogno_gateway.types.Mention` values that were really placed, so a mark never rides without its
token nor a token without its mark. Nothing to mark means the same text, byte for byte.

**Two people with one name are nobody.** Names are compared by their folded words, so «José» and «JOSE» are
one name: a notice that writes it calls neither, and :func:`named_in_notice` says between whom the doubt is,
for the caller to ask. Reading a name inside a text (folding accents, whole words) is the host's, and arrives
as :class:`NameReader`.

**The bot's own mention reads as the name of who speaks there.** Inside a WhatsApp text a mention is a
NUMBER, which the members see as a name and a model reads as a third person. :func:`own_mention_as_name`
writes the name in its place: in a line on its way to a model, and in what a model wrote on its way to the
room. Nobody else's mention is touched.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import AbstractSet, Any, Callable, Iterable, Mapping, Optional, Protocol, Sequence

from cogno_gateway.ingress.ids import AmbiguousId, normalize_whatsapp_id
from cogno_gateway.rooms._numbers import finite, whole
from cogno_gateway.types import MAX_MENTIONS, Mention

__all__ = [
    "Candidate",
    "NameReader",
    "NamedMembers",
    "VOCATIVE_LEAD_WORDS",
    "allowed",
    "as_vocative",
    "carries_own_mention",
    "lead_with",
    "mark_line",
    "named_in_notice",
    "notice_cap",
    "own_mention_as_name",
    "place_named",
]


class NameReader(Protocol):
    """How the host reads a person's name inside a text. Four functions, all pure."""

    def form(self, label: str) -> str:
        """``label`` in the form a sentence of the host may carry it: bounded, one line."""
        ...

    def words(self, text: str) -> "Sequence[str]":
        """The words of a text or of a name, folded."""
        ...

    def span(self, text: str, name: str) -> "Optional[tuple[int, int]]":
        """Where ``text`` first writes ``name`` as whole words, or ``None``."""
        ...

    def written_in(self, text: str, names: "Iterable[str]") -> "Sequence[str]":
        """Which of ``names`` the text writes; a name inside a longer one found there loses."""
        ...


@dataclass(frozen=True, repr=False)
class Candidate:
    """A member who MIGHT be marked: ``user_id`` at the provider (the value a
    :class:`~cogno_gateway.types.Mention` carries), the ``label`` they are shown by, and the host's
    ``role``. Its ``repr`` has none of them."""

    user_id: str
    label: str = ""
    role: str = ""


@dataclass(frozen=True, repr=False)
class NamedMembers:
    """Whom a text's names call (:func:`named_in_notice`). ``members`` is one person per name; ``ambiguous`` is,
    for each name the text writes that belongs to more than one person, all of them, in the order they were
    given. Nobody in ``ambiguous`` may be marked: the caller asks which one was meant. Its ``repr`` has only
    how many."""

    members: "tuple[Candidate, ...]" = ()
    ambiguous: "tuple[tuple[Candidate, ...], ...]" = ()

    def __repr__(self) -> str:
        return f"NamedMembers(members={len(self.members)}, ambiguous={len(self.ambiguous)})"


def notice_cap(most: int) -> int:
    """The ceiling of a notice's marks: ``most``, or what every channel accepts
    (:data:`~cogno_gateway.types.MAX_MENTIONS`) when that is less, so a send never fails for having too
    many. Whoever is over it keeps their plain name."""
    return min(whole(most, "most"), MAX_MENTIONS)


def allowed(author: "Optional[Candidate]", named: "Sequence[Candidate]", room: "AbstractSet[str]", *,
            cap: int, team_roles: "AbstractSet[str]", team_send: bool = False) -> "list[Mention]":
    """WHO this message may @-mention, in order and never past ``cap``:

    * the **author** of the turn, when they are a member of ``room``;
    * the people **named** in it, each only when a member of ``room``, and only when somebody of the team
      is speaking: the author's role is one of ``team_roles`` (compared exactly, so a blank or unknown
      role is not), or there is no author and the caller says ``team_send=True``. A guest never makes the
      bot call somebody else, and neither does an author who got lost on the way here.

    ``room`` is the provider ids of THAT room's members. Nobody outside it is ever marked, there is no
    «everyone», and each id comes once. Pure."""
    whole(cap, "cap")
    if isinstance(room, str) or isinstance(team_roles, str):
        raise ValueError("room and team_roles must be sets, not one string")
    out: "list[Mention]" = []
    seen: "set[str]" = set()
    here = {str(i) for i in room if i is not None}

    def add(c: Candidate) -> None:
        uid = str(getattr(c, "user_id", "") or "")
        if uid and uid not in seen and uid in here and len(out) < cap:
            seen.add(uid)
            out.append(Mention(user_id=uid, label=str(getattr(c, "label", "") or "")))

    if author is None:
        by_team = team_send is True
    else:
        add(author)
        role = getattr(author, "role", "")
        by_team = isinstance(role, str) and role in team_roles
    if by_team:
        for c in named:
            add(c)
    return out


def _token(channel: Any, mention: Mention) -> str:
    """The channel's token, or ``""`` for a channel that has none."""
    read = getattr(channel, "mention_token", None)
    return "" if read is None else str(read(mention.user_id, mention.label) or "")


#: How many words may stand BEFORE the name for it to be what the text opens with: a short greeting.
VOCATIVE_LEAD_WORDS = 2
#: What may follow a name that calls somebody (the end of the text counts too). A name followed by another
#: word may be the start of somebody else's, so the token never takes its place.
_VOCATIVE_CLOSE = ",!?.:;\u2026"
#: A sentence that ended before the name: the name no longer opens the text.
_SENTENCE_END = ".!?\u2026\n"
#: How many places of one name are looked at before giving up and marking nobody.
_MAX_PLACES = 64


def _span(names: NameReader, text: str, name: str) -> "Optional[tuple[int, int]]":
    """``names.span``, believed only when it is a real piece of ``text``."""
    found = names.span(text, name)
    if found is None:
        return None
    start, end = found
    return (start, end) if 0 <= start < end <= len(text) else None


def _vocative_span(names: NameReader, text: str, label: str) -> "Optional[tuple[int, int]]":
    """Where ``text`` OPENS by calling this member, or ``None``: their name whole, else its first word,
    after at most :data:`VOCATIVE_LEAD_WORDS` words, with no sentence ended before it and a mark that
    closes a vocative (or the end) right after."""
    full = str(names.form(str(label or "")) or "").strip()
    if not full:
        return None
    first = full.split()[0]
    for form in (full,) if first == full else (full, first):
        span = _span(names, text, form)
        if span is None:
            continue
        before, after = text[:span[0]], text[span[1]:].lstrip(" ")
        if any(ch in before for ch in _SENTENCE_END) or len(names.words(before)) > VOCATIVE_LEAD_WORDS:
            continue
        if after and after[0] not in _VOCATIVE_CLOSE:
            continue
        return span
    return None


def lead_with(channel: Any, text: str, mentions: "Sequence[Mention]",
              names: NameReader) -> "tuple[str, list[Mention]]":
    """Put each mention's token at the START of ``text``, in order. When the text already opens by calling
    that member («Zorbo, …», «Oi Zorbo, …») the token TAKES THE NAME'S PLACE, or the name would be read
    twice. Returns ``(text to send, mentions placed)``; a member whose token is empty is in neither."""
    tokens: "list[str]" = []
    placed: "list[Mention]" = []
    out = text
    for m in mentions:
        tok = _token(channel, m)
        if not tok:
            continue
        span = _vocative_span(names, out, m.label)
        if span is None:
            tokens.append(tok)
        else:
            out = out[:span[0]] + tok + out[span[1]:]
        placed.append(m)
    if not placed:
        return text, []
    return (f"{' '.join(tokens)} {out}" if tokens else out), placed


def as_vocative(channel: Any, text: str, mentions: "Sequence[Mention]", *,
                name: str) -> "tuple[str, list[Mention]]":
    """A host's text that opens with ``name``, with that name turned into the FIRST mention's token. Marks
    nobody, and changes nothing, when there is no mention, no name, no token, or the text opens with
    something else."""
    if not mentions or not name or not text.startswith(name):
        return text, []
    tok = _token(channel, mentions[0])
    return (tok + text[len(name):], [mentions[0]]) if tok else (text, [])


def _alone_span(names: NameReader, text: str, label: str) -> "Optional[tuple[int, int]]":
    """The first place ``text`` writes ``label`` and not the start of a longer name: «Ana Paula, confirm»
    does not name the member «Ana». A place followed, after spaces only, by a word with a capital is
    skipped, and after :data:`_MAX_PLACES` of them the answer is ``None``: marking nobody is the safe side
    of the doubt."""
    start = 0
    for _ in range(_MAX_PLACES):
        span = _span(names, text[start:], label)
        if span is None:
            return None
        a, b = span[0] + start, span[1] + start
        after = text[b:].lstrip(" \t")
        if len(after) == len(text) - b or not after[:1].isupper():
            return a, b
        start = b
    return None


def _people(owners: "Iterable[Candidate]") -> "tuple[Candidate, ...]":
    """The different PEOPLE among candidates of one name. Somebody listed twice under one id is one person;
    a candidate with no id is not known to be anybody else."""
    out: "list[Candidate]" = []
    seen: "set[str]" = set()
    for c in owners:
        uid = str(getattr(c, "user_id", "") or "")
        if uid and uid in seen:
            continue
        seen.add(uid)
        out.append(c)
    return tuple(out)


def named_in_notice(text: str, members: "Sequence[Candidate]", names: NameReader) -> NamedMembers:
    """The members whose name a notice WRITES, for :func:`allowed` to decide on, and the names it writes that
    belong to more than one of them.

    Members are grouped by the folded words of their label (``names.words``), so two spellings of one name are
    one name. A name of two people calls NEITHER, whatever the order of ``members``: they come back in
    ``ambiguous``. A name that only opens a longer one calls nobody either, and a member with no label is
    never found."""
    by_name: "dict[tuple[str, ...], list[Candidate]]" = {}
    for c in members:
        words = tuple(names.words(str(getattr(c, "label", "") or "")))
        if words:
            by_name.setdefault(words, []).append(c)
    spelled = {str(owners[0].label).strip(): _people(owners) for owners in by_name.values()}
    called: "list[Candidate]" = []
    ambiguous: "list[tuple[Candidate, ...]]" = []
    for name in names.written_in(text, list(spelled)):
        people = spelled.get(name, ())
        if not people or _alone_span(names, text, name) is None:
            continue
        if len(people) == 1:
            called.append(people[0])
        else:
            ambiguous.append(people)
    return NamedMembers(tuple(called), tuple(ambiguous))


def _accepts(channel: Any) -> int:
    """How many marks this channel takes in one message: its own ``max_mentions`` when it says a whole
    number, never more than that, and the library's ceiling when it says nothing."""
    said = finite(getattr(channel, "max_mentions", None) or MAX_MENTIONS)
    return MAX_MENTIONS if said is None else max(0, int(said))


def place_named(channel: Any, text: str, marks: "Sequence[Mention]", names: NameReader, *,
                start_at: int = 0) -> "tuple[str, list[Mention]]":
    """Swap the first place each mark's name is written in ``text`` for the channel's token, IN PLACE.
    Returns ``(text to send, mentions placed)``.

    A mark with no token (the channel cannot notify this member), with no label, or whose name is no longer
    in the text keeps the plain words and does not ride; and neither does one whose name, by its folded words,
    is also another person's in ``marks``: the text does not say which of them it wrote. No more than the
    channel accepts are placed, so the send cannot fail for excess marks.

    ``start_at`` is where the text the names were READ from begins: a frame the host writes around a notice
    («Notice from {sender}: …») holds the sender's name, which is nobody to be called."""
    accepts = _accepts(channel)
    head = max(0, min(int(start_at or 0), len(text)))
    out = text
    placed: "list[Mention]" = []
    owners: "dict[tuple[str, ...], set[str]]" = {}
    for m in marks:
        owners.setdefault(tuple(names.words(str(m.label or ""))), set()).add(str(m.user_id))
    for m in marks:
        if len(placed) >= accepts:
            break
        tok = _token(channel, m)
        if not tok or not m.label or len(owners[tuple(names.words(str(m.label)))]) > 1:
            continue
        span = _alone_span(names, out[head:], m.label)
        if span is None:
            continue
        out = out[:span[0] + head] + tok + out[span[1] + head:]
        placed.append(m)
    return out, placed


def mark_line(marks: "Sequence[Mention]", *, templates: "Mapping[str, str]", language: str,
              fallback: str, form: "Callable[[str], str]") -> str:
    """The line a proposal shows before somebody confirms it: who will be marked. ``templates`` is the
    host's sentence per language, with one ``{names}`` in it, and ``fallback`` the language used for one
    it does not have; ``form`` is the host's form of a name somebody typed. ``""`` when nobody is
    marked."""
    who = [n for n in (form(str(m.label or "")) for m in marks) if n]
    if not who:
        return ""
    template = templates[language if language in templates else fallback]
    return template.replace("{names}", ", ".join(who))


#: "@<digits>" as a WHOLE word: how WhatsApp writes a mention inside a text. A "+", and the domain that the
#: channel never writes there and a model may, are part of it. With a word right before it the "@" belongs to
#: an address, and after a "/" to a link: neither is a mention.
_ID_TOKEN = re.compile(r"(?<![\w@/])@(\+?\d+(?:@(?:lid|s\.whatsapp\.net))?)(?!\w)")


def _who(value: str) -> str:
    """The number, or the opaque id, that a WhatsApp id holds: a mention inside a text has no domain, so it
    is compared without one. ``""`` for what the reader of a sender's number cannot read as one contact."""
    try:
        return normalize_whatsapp_id(value).partition("@")[0]
    except AmbiguousId:
        return ""


def _own_tokens(text: str, own_ids: "Iterable[str]") -> "list[re.Match[str]]":
    """The mentions of ``text`` that name one of ``own_ids``, the two compared WHOLE."""
    if isinstance(own_ids, str):
        raise ValueError("own_ids must be a collection of ids, not one string")
    own = {_who(i) for i in own_ids if i} - {""}
    return [m for m in _ID_TOKEN.finditer(text) if _who(m.group(1)) in own] if own else []


def carries_own_mention(text: str, own_ids: "Iterable[str]") -> bool:
    """Does ``text`` mention the bot by one of its ids? For a caller that reads the name only then."""
    return bool(_own_tokens(text, own_ids))


def own_mention_as_name(text: str, own_ids: "Iterable[str]", name: str) -> str:
    """``text`` with the bot's own mention written as ``name``, which is what the members read there.

    ``own_ids`` are the bot's ids in THAT room: ``bot_lid`` of its
    :class:`~cogno_gateway.groups.registry.Group`. With none known, or none of them in the text, ``text``
    itself comes back. Another member's mention never moves, and an id that only starts like the bot's is
    another member's.

    With no ``name`` the mention goes, and the blank before it with it. A text that is nothing but the mention
    stays as it was: an empty one says less. It never raises over what somebody wrote."""
    out, at = "", 0
    for m in _own_tokens(text, own_ids):
        before = text[at:m.start()]
        out += before + name if name else before.rstrip(" \t")
        at = m.end()
    if not at:
        return text
    out += text[at:]
    return out if name else out.strip() or text
