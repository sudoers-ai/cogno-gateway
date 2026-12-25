"""
cogno_gateway.relay.preferred — one person on several channels, and one message to them.

A directory keeps one contact per channel, so a person who writes on WhatsApp and on Telegram is two
contacts. When somebody linked the two and said which channel that person prefers, a message to either one
goes there. Two functions hold the rule:

* :meth:`PreferredChannel.route` — which contact a message goes to. The preferred one is used only when
  the two are linked, have the same role, it is active, the company has that channel, it is not the sender,
  and whoever wrote the message did not name another channel. Anything else, a directory that does not
  answer included, is the contact the message was addressed to.
* :meth:`PreferredChannel.send_by` — the send, and the ONE rule about trying the other channel: only when
  the first certainly delivered nothing. **An answer that leaves a doubt is the end of it**, because the
  person would get the message twice, once on each phone. The channel in doubt is named in the result, and a
  sender that tries again later hands it back as ``held``: only that channel is tried from then on.

Who is linked to whom, what a role is and how a channel is called are the host's: they arrive in
:class:`PeopleRules`. The contacts are the host's own objects, read only through those rules and through
``user_id`` and ``label``. A log line has the channel's name and an exception's class, never a person.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from typing import Any, Awaitable, Callable, Optional, Sequence

from cogno_gateway.relay._log import Digest, digest_of
from cogno_gateway.relay.delivery import DeliveryState, SendOutcome, may_have_arrived, state_of
from cogno_gateway.types import SendResult

__all__ = [
    "Attempt",
    "ChannelInDoubt",
    "PeopleRules",
    "PreferredChannel",
    "Reaches",
    "Route",
]

logger = logging.getLogger(__name__)

#: ``(tenant_id, contact) -> bool``: does the company have the contact's own channel?
Reaches = Callable[[str, Any], bool]
#: One send to one contact. What the channel answered goes into the list it is handed.
Attempt = Callable[[Any, "Optional[list[Any]]"], Awaitable[Any]]


def _one_line(text: Any, limit: int = 120) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[:limit - 1] + "…"


@dataclass(frozen=True)
class Route:
    """The contact to send to. ``channel`` is empty when the preference decided nothing. ``doubt`` is the
    channel that failed without saying whether the message arrived (:meth:`PreferredChannel.send_by`).
    ``name_form`` is how a name typed by a person is put in a line: one line of at most 120 characters
    when nobody says."""

    row: Any = field(repr=False)
    channel: str = ""
    doubt: str = ""
    name_form: Callable[[Any], str] = field(default=_one_line, repr=False, compare=False)

    @property
    def name(self) -> str:
        """The person as a confirmation names them, with the channel when the preference chose it."""
        label = str(getattr(self.row, "label", "") or "")
        return f"{self.name_form(label)} ({self.channel})" if self.channel else label


#: What an attempt may return that says itself what became of the message.
_ANSWERS = (DeliveryState, SendOutcome, SendResult)


def _delivered(done: Any) -> bool:
    return state_of(done) is DeliveryState.SENT


class ChannelInDoubt(RuntimeError):
    """The only channel this message may still go to is no channel of the person any more."""


@dataclass(frozen=True)
class PeopleRules:
    """What the host knows of its contacts. Every one is a plain function of the host's own rows.

    ``enabled()`` whether linking is on at all; ``link_id(row)`` the person a contact is linked to, or
    ``""``; ``members(rows, row)`` the contacts of ``row``'s person among ``rows``;
    ``linked(directory, tenant_id, row)`` the OTHER contacts of that person, read now;
    ``preferred(rows)`` the one of the preferred channel, or ``None``; ``same_role(a, b)``;
    ``active(row)``; ``receives(row)`` whether a message can be pushed to that contact at all;
    ``provider(row)`` the channel the contact was seen on, as it is stored; ``family(provider)`` the
    adapter family of it; ``channel_name(row)`` the channel as people say it; ``names(written)`` the
    channels somebody wrote beside a name ("Ana (WhatsApp)"), in the form ``fold`` gives a channel's name.
    """

    enabled: Callable[[], bool]
    link_id: Callable[[Any], str]
    members: Callable[[Sequence[Any], Any], Sequence[Any]]
    linked: Callable[[Any, str, Any], Awaitable[Sequence[Any]]]
    preferred: Callable[[Sequence[Any]], Any]
    same_role: Callable[[Any, Any], bool]
    active: Callable[[Any], bool]
    receives: Callable[[Any], bool]
    provider: Callable[[Any], str]
    family: Callable[[str], str]
    channel_name: Callable[[Any], str]
    names: Callable[[str], "frozenset[str]"]
    fold: Callable[[str], str] = str.casefold
    name_form: Callable[[Any], str] = _one_line


class PreferredChannel:
    """The rule over one host's contacts. ``digest`` makes the tenant's digest for a log line."""

    def __init__(self, people: PeopleRules, *, digest: Optional[Digest] = None) -> None:
        self.people = people
        self._digest = digest

    def _route(self, row: Any, channel: str = "") -> Route:
        return Route(row, channel, name_form=self.people.name_form)

    def reached_by(self, registry: Any, tenant_id: str, row: Any) -> bool:
        """Does the company have this contact's own channel? The family has to match: a registry may answer
        the only channel of a company whatever the contact's is, and a Telegram id is nobody on
        WhatsApp."""
        provider = str(self.people.provider(row) or "")
        find = getattr(registry, "for_provider", None)
        if find is None or not provider or not tenant_id or not self.people.receives(row):
            return False
        reg = find(tenant_id, provider)
        if reg is None:
            return False
        family = str(getattr(reg, "provider", "") or getattr(reg.channel, "name", "") or "")
        return self.people.family(family) == self.people.family(provider)

    def names_channel(self, written: str, row: Any) -> bool:
        """Did the person write this contact's channel beside the name?"""
        return self.people.fold(self.people.channel_name(row)) in self.people.names(written)

    def written_label(self, row: Any, written: str) -> str:
        """The label a scheduled message keeps: with the channel when it was written, so the hour of the
        send obeys it as the hour of the request did."""
        if self.people.enabled() and self.people.link_id(row) and self.names_channel(written, row):
            return f"{row.label} ({self.people.channel_name(row)})"
        return row.label

    def usable(self, chosen: Any, row: Any, tenant_id: str, reaches: "Optional[Reaches]") -> bool:
        """Is the preferred contact one a message to ``row`` may go to? Same role, active, and on a channel
        the company has."""
        return bool(chosen is not None and reaches is not None and self.people.same_role(chosen, row)
                    and self.people.active(chosen) and reaches(tenant_id, chosen))

    def same_person(self, near: "Sequence[Any]", tenant_id: str,
                    reaches: "Optional[Reaches]") -> Any:
        """When a name matched several contacts and they are ALL one linked person of one role: the contact
        of the preferred channel. ``None`` otherwise, and the host asks which one was meant."""
        if reaches is None or len(near) < 2 or not self.people.enabled():
            return None
        if len(self.people.members(near, near[0])) != len(near) or not all(
                self.people.same_role(near[0], r) for r in near):
            return None
        chosen = self.people.preferred(near)
        return chosen if self.usable(chosen, near[0], tenant_id, reaches) else None

    async def route(self, directory: Any, reaches: "Optional[Reaches]", tenant_id: str, row: Any, *,
                    written: str = "", sender_id: str = "") -> Route:
        """The contact this message goes to. A contact that is not linked costs no read; a directory that
        does not answer changes nothing, and is logged."""
        if (reaches is None or row is None or not self.people.enabled()
                or not self.people.link_id(row) or self.names_channel(written, row)):
            return self._route(row)
        try:
            others = await self.people.linked(directory, tenant_id, row)
            chosen = self.people.preferred([row, *others]) if others else None
            if (chosen is None or (sender_id and chosen.user_id == sender_id)
                    or not self.usable(chosen, row, tenant_id, reaches)):
                return self._route(row)
        except Exception as exc:  # noqa: BLE001 — a preference that cannot be read changes nothing
            logger.warning("event=preferred_channel_read_failed tenant_sha=%s error=%s",
                           digest_of(self._digest, tenant_id), type(exc).__name__)
            return self._route(row)
        return self._route(row if chosen.user_id == row.user_id else chosen,
                           self.people.channel_name(chosen))

    async def others(self, directory: Any, tenant_id: str, origin: Any) -> "list[Route]":
        """The other contacts of the person a message to ``origin`` may go to: same role, active."""
        rows = await self.people.linked(directory, tenant_id, origin)
        return [self._route(r, self.people.channel_name(r)) for r in rows
                if self.people.same_role(r, origin) and self.people.active(r)]

    async def send_by(self, way: Route, origin: Any, attempt: Attempt, *,
                      ok: "Callable[[Any], bool]" = _delivered, held: str = "", directory: Any = None,
                      tenant_id: str = "", only_contact_reports: bool = True,
                      silence_is_refusal: bool = False) -> "tuple[Route, Any]":
        """Send by ``way``; when that channel certainly delivered nothing, by ``origin``. Never both when
        either may have arrived: the route then names the channel in doubt (:attr:`Route.doubt`) and
        nothing else is tried.

        ``attempt(row, report)`` sends to one contact and appends to ``report`` what the channel answered or
        raised (:func:`~cogno_gateway.relay.delivery.may_have_arrived` reads it). An attempt that returns a
        ``DeliveryState``, a :class:`~cogno_gateway.relay.delivery.SendOutcome` or a ``SendResult`` is read by
        its state, report or no report and whatever ``ok`` says: an answer that says "not ok" is an object
        like any other, and is no delivery for being one. ``ok`` says whether anything else that is returned
        is a delivery; without one, only a bare ``True`` is.

        ``held`` is the doubt an earlier try left, handed back by a sender that tries again: only that
        channel is tried, whatever the preference says by then. It is looked for among ``way``, ``origin``
        and then all the linked contacts of the person (``directory`` is read only in that last case), and
        :class:`ChannelInDoubt` is raised when none is on it any more.

        Two options loosen what is a doubt, each one a way to send twice:

        * ``only_contact_reports=False`` hands no report when there is only one contact to send to, so a
          lost answer there comes back with no doubt named;
        * ``silence_is_refusal=True`` reads an attempt that failed and reported nothing as one that never
          reached a channel. It is safe only when ``attempt`` reports every call it makes."""
        name = self.people.channel_name
        back = self._route(origin, name(origin))

        def _went(done: Any) -> bool:
            return _delivered(done) if isinstance(done, _ANSWERS) else bool(ok(done))

        def _doubt(there: Route, done: Any, report: "list[Any]") -> str:
            if _went(done):
                return ""
            if isinstance(done, _ANSWERS):
                return name(there.row) if state_of(done) is DeliveryState.UNKNOWN else ""
            if not report:
                return "" if silence_is_refusal is True else name(there.row)
            return name(there.row) if any(may_have_arrived(a) for a in report) else ""

        if held:
            near = next((w for w in (way, back) if w.row is not None and name(w.row) == held), None)
            if near is None:
                near = next((w for w in await self.others(directory, tenant_id, origin)
                             if name(w.row) == held), None)
            if near is None:
                raise ChannelInDoubt("the channel in doubt is no channel of this person")
            done = await attempt(near.row, None if near.row is origin and only_contact_reports is False
                                 else [])
            return replace(near, doubt="" if _went(done) else held), done
        if way.row is origin:
            if only_contact_reports is False:
                return way, await attempt(origin, None)
            report: "list[Any]" = []
            done = await attempt(origin, report)
            return replace(way, doubt=_doubt(way, done, report)), done

        report = []
        done = await attempt(way.row, report)
        doubt = _doubt(way, done, report)
        rehearsed = isinstance(done, _ANSWERS) and state_of(done) is DeliveryState.REHEARSED
        if _went(done) or doubt or rehearsed:
            return replace(way, doubt=doubt), done
        logger.warning("event=preferred_channel_down")
        report = []
        done = await attempt(origin, report)
        return replace(back, doubt=_doubt(back, done, report)), done
