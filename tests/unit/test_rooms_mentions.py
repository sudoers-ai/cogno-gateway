"""Who a message to a room may mark, and where the mark goes."""

from __future__ import annotations

import itertools
from types import SimpleNamespace

import pytest

from cogno_gateway.rooms.mentions import (
    Candidate,
    NamedMembers,
    allowed,
    as_vocative,
    carries_own_mention,
    lead_with,
    mark_line,
    named_in_notice,
    notice_cap,
    own_mention_as_name,
    place_named,
)
from cogno_gateway.types import MAX_MENTIONS, Mention

from tests.unit.rooms_fakes import Names

NAMES = Names()
TEAM = frozenset({"OWNER", "HELPER"})
ANA, BIA = Mention("1", "Ana"), Mention("2", "Bia Rosa")


class Channel:
    """A channel that marks by id; ``silent`` ids have no token."""

    def __init__(self, silent=(), **more):
        self.silent = silent
        self.__dict__.update(more)

    def mention_token(self, user_id, label):
        return "" if user_id in self.silent else f"@{user_id}"


def who(mentions) -> list:
    return [m.user_id for m in mentions]


# ── who ───────────────────────────────────────────────────────────────────────────────────────────

def test_a_notice_never_asks_for_more_than_a_channel_takes():
    assert notice_cap(2) == 2 and notice_cap(MAX_MENTIONS + 9) == MAX_MENTIONS
    for bad in (0, -1, True, None):
        with pytest.raises(ValueError):
            notice_cap(bad)


@pytest.mark.parametrize("role, reach", [
    ("OWNER", ["9", "1", "2"]), ("HELPER", ["9", "1", "2"]), ("GUEST", ["9"]), ("", ["9"]), ("owner", ["9"]),
    (None, ["9"]), (["OWNER"], ["9"])], ids=lambda v: repr(v))
def test_only_the_team_calls_somebody_else(role, reach):
    named = [Candidate("1", "Ana"), Candidate("2", "Bia")]
    assert who(allowed(Candidate("9", "Me", role), named, {"1", "2", "9"}, cap=5, team_roles=TEAM)) == reach


def test_a_send_with_no_author_marks_only_when_the_caller_says_it_is_the_teams():
    named, room = [Candidate("1", "Ana")], {"1"}
    assert allowed(None, named, room, cap=5, team_roles=TEAM) == []
    assert allowed(None, named, room, cap=5, team_roles=TEAM, team_send=1) == []
    assert allowed(None, named, room, cap=5, team_roles=TEAM, team_send=True) == [Mention("1", "Ana")]
    # With an author the author decides: the flag lifts nobody.
    guest = Candidate("9", "Me", "GUEST")
    assert allowed(guest, named, {"1", "9"}, cap=5, team_roles=TEAM, team_send=True) == [Mention("9", "Me")]


def test_nobody_outside_the_room_and_nobody_twice_and_never_past_the_cap():
    author = Candidate("9", "Me", "OWNER")
    named = [Candidate("1"), Candidate("7"), Candidate("1"), Candidate(""), Candidate("2"), Candidate("3")]
    assert who(allowed(author, named, {"1", "2", "3", ""}, cap=2, team_roles=TEAM)) == ["1", "2"]
    assert allowed(author, named, set(), cap=2, team_roles=TEAM) == []


def test_what_nobody_filled_in_is_never_a_name():
    """A ``None`` is not a person called «None», nor a token that says so."""
    assert allowed(Candidate(None, "Me"), [], {"None", "1"}, cap=2, team_roles=TEAM) == []
    assert allowed(Candidate("1", None), [], {"1"}, cap=2, team_roles=TEAM) == [Mention("1", "")]
    assert named_in_notice("None, come", [Candidate("1", None)], NAMES) == NamedMembers()
    nameless = Mention("1", None)
    assert lead_with(Channel(), "None, come", [nameless], NAMES) == ("@1 None, come", [nameless])
    assert mark_line([nameless], templates={"en": "{names}"}, language="en", fallback="en", form=NAMES.form) == ""
    mute = SimpleNamespace(mention_token=lambda user_id, label: None)
    assert lead_with(mute, "Ana, hi", [ANA], NAMES) == ("Ana, hi", [])
    assert place_named(mute, "Ana, hi", [ANA], NAMES) == ("Ana, hi", [])
    assert place_named(Channel(), "Ana, hi", [ANA], NAMES, start_at=None) == ("@1, hi", [ANA])


def test_what_who_refuses():
    for bad in (0, -1, True, None, 1.5):
        with pytest.raises(ValueError, match="cap"):
            allowed(None, [], set(), cap=bad, team_roles=TEAM)
    for given in (dict(room="12", team_roles=TEAM), dict(room={"1"}, team_roles="OWNER")):
        with pytest.raises(ValueError, match="sets"):
            allowed(None, [], given["room"], cap=1, team_roles=given["team_roles"])


def test_a_candidate_does_not_print_who_it_is():
    shown = repr(Candidate("user-w", "Zoe", "OWNER"))
    assert "user-w" not in shown and "Zoe" not in shown and "OWNER" not in shown


# ── at the start of a reply ───────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text, out", [
    ("Hello.", "@1 Hello."), ("Ana, hello.", "@1, hello."), ("Hi Ana! Hello.", "Hi @1! Hello."),
    ("ana", "@1"), ("Ana  , hi", "@1  , hi"), ("Ana went home.", "@1 Ana went home."),
    ("Ok. Ana, hello.", "@1 Ok. Ana, hello."), ("so then well Ana, hello", "@1 so then well Ana, hello"),
    ("very good Ana, hello", "very good @1, hello"), ("", "@1 ")])
def test_the_token_opens_the_reply_or_takes_the_names_place(text, out):
    assert lead_with(Channel(), text, [ANA], NAMES) == (out, [ANA])


def test_a_first_name_also_opens_a_reply():
    assert lead_with(Channel(), "Bia, hello", [BIA], NAMES) == ("@2, hello", [BIA])
    assert lead_with(Channel(), "Bia Rosa, hello", [BIA], NAMES) == ("@2, hello", [BIA])


def test_a_member_with_no_token_is_in_neither():
    assert lead_with(Channel(silent=("1",)), "Ana, hi", [ANA], NAMES) == ("Ana, hi", [])
    assert lead_with(Channel(silent=("1",)), "hi", [ANA, BIA], NAMES) == ("@2 hi", [BIA])
    assert lead_with(SimpleNamespace(), "Ana, hi", [ANA], NAMES) == ("Ana, hi", [])
    assert lead_with(Channel(), "hi", [Mention("1", "")], NAMES) == ("@1 hi", [Mention("1", "")])


def test_a_name_at_the_start_of_a_hosts_text():
    assert as_vocative(Channel(), "Ana, a pause.", [ANA, BIA], name="Ana") == ("@1, a pause.", [ANA])
    for text, mentions, name in (("Ana, x", [], "Ana"), ("Ana, x", [ANA], ""), ("Oh Ana", [ANA], "Ana")):
        assert as_vocative(Channel(), text, mentions, name=name) == (text, [])
    assert as_vocative(Channel(silent=("1",)), "Ana, x", [ANA], name="Ana") == ("Ana, x", [])


# ── inside a notice ───────────────────────────────────────────────────────────────────────────────

def called(text, *members) -> list:
    """Whom ``text`` calls, when there is no doubt about anybody."""
    out = named_in_notice(text, members, NAMES)
    assert out.ambiguous == ()
    return list(out.members)


def test_a_name_two_members_share_calls_neither():
    one, two, bia = Candidate("1", "Ana"), Candidate("2", " Ana "), Candidate("3", "Bia")
    assert named_in_notice("Ana and Bia, confirm", [one, two, bia, Candidate("4")], NAMES) == NamedMembers(
        (bia,), ((one, two),))
    assert called("Ana and Bia, confirm", one, bia) == [one, bia]
    assert called("Bia, confirm", one, two, bia) == [bia]                  # a doubt nobody wrote is not one


#: One name, as different people write it.
ONE_NAME = ["José Lima", "JOSE LIMA", "Jose  Lima", "josé lima"]


@pytest.mark.parametrize("written", ONE_NAME)
@pytest.mark.parametrize("labels", list(itertools.permutations(ONE_NAME, 2)), ids=lambda v: "/".join(v))
def test_two_spellings_of_one_name_call_neither_whatever_the_order(labels, written):
    one, two = Candidate("1", labels[0]), Candidate("2", labels[1])
    said = named_in_notice(f"{written}, confirm", [one, two, Candidate("3", "Bia")], NAMES)
    assert said == NamedMembers((), ((one, two),))
    assert allowed(None, said.members, {"1", "2", "3"}, cap=5, team_roles=TEAM, team_send=True) == []


def test_one_person_listed_under_two_spellings_is_one_person():
    one, again = Candidate("1", "José"), Candidate("1", "JOSE")
    assert called("Jose, confirm", one, again) == [one] and called("Jose, confirm", again, one) == [again]
    # With no id nobody can say that they are the same.
    nobody = Candidate("", "José"), Candidate("", "José")
    assert named_in_notice("Jose, confirm", nobody, NAMES) == NamedMembers((), (nobody,))


def test_what_a_name_resolved_to_does_not_print_who_it_is():
    said = named_in_notice("Zoe and Bia", [Candidate("w1", "Zoe"), Candidate("w2", "ZOE"), Candidate("w3", "Bia")], NAMES)
    assert repr(said) == "NamedMembers(members=1, ambiguous=1)"


def test_a_name_that_only_opens_a_longer_one_is_not_that_member():
    ana = Candidate("1", "Ana")
    assert called("Ana Paula, confirm", ana) == []
    assert called("Ana Paula and Ana, confirm", ana) == [ana]
    assert called("anagram", ana) == []
    assert called("Ana Paula, confirm", ana, Candidate("2", "ANA")) == []


def test_the_token_takes_the_names_place_in_a_notice():
    text = "Ana Paula, Ana and Bia Rosa: confirm"
    assert place_named(Channel(), text, [ANA, BIA], NAMES) == ("Ana Paula, @1 and @2: confirm", [ANA, BIA])
    assert place_named(Channel(silent=("1",)), text, [ANA, BIA], NAMES)[1] == [BIA]
    assert place_named(Channel(), "nobody", [ANA, Mention("3", "")], NAMES) == ("nobody", [])


def test_two_marks_of_one_name_are_placed_nowhere():
    """The text does not say which of the two it wrote, so the first of the list does not get it."""
    one, two = Mention("1", "José"), Mention("7", "JOSE")
    for marks in ([one, two, BIA], [two, one, BIA]):
        for text in ("José, Bia Rosa", "Jose and José, Bia Rosa"):
            assert place_named(Channel(), text, marks, NAMES) == (text.replace("Bia Rosa", "@2"), [BIA])
    assert place_named(Channel(), "José, come", [one, one], NAMES) == ("@1, come", [one])


def test_the_frame_of_a_notice_holds_nobody_to_be_called():
    text = "From Ana: Ana, come"
    assert place_named(Channel(), text, [ANA], NAMES, start_at=len("From Ana: ")) == ("From Ana: @1, come", [ANA])
    assert place_named(Channel(), text, [ANA], NAMES, start_at=999) == (text, [])
    assert place_named(Channel(), text, [ANA], NAMES, start_at=-5)[0] == "From @1: Ana, come"


@pytest.mark.parametrize("says, placed", [(1, 1), (None, 2), (0, 2), (-1, 0), ("x", 2), (float("nan"), 2)],
                         ids=lambda v: repr(v))
def test_no_more_marks_than_the_channel_takes(says, placed):
    assert len(place_named(Channel(max_mentions=says), "Ana and Bia Rosa", [ANA, BIA], NAMES)[1]) == placed


def test_a_reader_of_names_is_not_believed_past_the_text():
    for wrong in ((-1, 2), (2, 2), (0, 99), (3, 1)):
        class Wrong(Names):
            def span(self, text, name):
                return wrong
        assert place_named(Channel(), "Ana, hi", [ANA], Wrong()) == ("Ana, hi", [])
        assert lead_with(Channel(), "Ana, hi", [ANA], Wrong()) == ("@1 Ana, hi", [ANA])


def test_looking_for_a_name_ends():
    text = "Ana Paula, " * 500 + "Ana, hi"
    calls = []

    class Counting(Names):
        def span(self, text, name):
            calls.append(1)
            at = text.find("Ana")
            return (at, at + 3) if at >= 0 else None

    assert place_named(Channel(), text, [ANA], Counting()) == (text, [])
    assert len(calls) == 64


def test_the_line_that_says_who_will_be_marked():
    given = dict(templates={"en": "Marks {names}.", "es": "Marca a {names}."}, fallback="en", form=NAMES.form)
    assert mark_line([ANA, Mention("3", ""), BIA], language="es", **given) == "Marca a Ana, Bia Rosa."
    assert mark_line([ANA], language="fr", **given) == "Marks Ana."
    assert mark_line([Mention("3", "")], language="en", **given) == "" == mark_line([], language="en", **given)


def test_who_is_one_person_and_who_is_not_known_to_be():
    """One id written as a number and as text is one person; two candidates with no id are not known to be one,
    so their name calls neither."""
    marks = [Mention(7, "Ana"), Mention("7", "ANA")]
    assert place_named(Channel(), "Ana, come", marks, NAMES)[0] == "@7, come"
    for no_id in ("", None):
        said = named_in_notice("Ana, come", [Candidate(no_id, "Ana"), Candidate(no_id, "ANA")], NAMES)
        assert said.members == () and [len(group) for group in said.ambiguous] == [2]
    assert place_named(Channel(), "Ana, come", [Mention("7", None), Mention("8", "Ana")], NAMES)[0] == "@8, come"


def test_a_name_the_reader_made_up_is_nobodys():
    class Inventive(Names):
        def written_in(self, text, names):
            return ["Come", *super().written_in(text, names)]

    said = named_in_notice("Ana, come", [Candidate("7", "Ana")], Inventive())
    assert [c.user_id for c in said.members] == ["7"] and said.ambiguous == ()


# ── the bot's own mention ─────────────────────────────────────────────────────────────────────────
PHONE, LID, OTHER = f"55110000{7:05d}", f"9900{7:011d}", f"9900{8:011d}"      # the bot by its two ids; a member
OWN = (f"{LID}@lid", f"{PHONE}:3@s.whatsapp.net")                             # as a provider writes them


@pytest.mark.parametrize("text, out", [
    pytest.param(f"@{LID}, what time is it?", "Leaf, what time is it?", id="opening a line"),
    pytest.param(f"ask @{LID} about it", "ask Leaf about it", id="inside a line"),
    pytest.param(f"@+{PHONE} hi", "Leaf hi", id="with a plus"),
    pytest.param(f"hi @{LID}@lid!", "hi Leaf!", id="with the domain of an opaque id"),
    pytest.param(f"hi @{PHONE}@s.whatsapp.net", "hi Leaf", id="with the domain of a phone"),
    pytest.param(f"@{LID} and (@+{PHONE})", "Leaf and (Leaf)", id="two in one text"),
    pytest.param(f"@{LID}@{LID}", f"Leaf@{LID}", id="the second glued to the first"),
    pytest.param(f"@{LID}", "Leaf", id="alone"),
    pytest.param(f"one\n@{LID}\ttwo", "one\nLeaf\ttwo", id="between a line break and a tab"),
])
def test_the_bots_own_mention_reads_as_its_name(text, out):
    assert carries_own_mention(text, OWN) is True
    assert own_mention_as_name(text, OWN, "Leaf") == out


@pytest.mark.parametrize("text", [
    pytest.param(f"write to leaf@{LID} today", id="an address"),
    pytest.param(f"leaf_@{LID}", id="an address that ends in a mark"),
    pytest.param(f"é@{LID}", id="an accented letter before"),
    pytest.param(f"https://example.test/@{LID}/posts", id="a link"),
    pytest.param(f"@@{LID}", id="a second at"),
    pytest.param(f"@{LID}a", id="a letter after"),
    pytest.param(f"@{LID}é", id="an accented letter after"),
    pytest.param(f"@{OTHER}, what time is it?", id="another member"),
    pytest.param(f"@{LID}0", id="an id that starts the same"),
    pytest.param(f"@{LID[:-1]}", id="the start of the id"),
    pytest.param(f"@0{LID}", id="an id that ends the same"),
    pytest.param(f"@ {LID}", id="a blank inside"),
    pytest.param(LID, id="no at"),
    pytest.param("@", id="an at alone"),
    pytest.param("", id="blank"),
    pytest.param("nobody is called", id="no mention"),
    pytest.param("@+" + "9" * 24, id="too long for a phone"),
])
def test_what_is_no_mention_of_the_bot_stays_as_it_was(text):
    for name in ("Leaf", ""):
        assert carries_own_mention(text, OWN) is False
        assert own_mention_as_name(text, OWN, name) is text


def test_another_members_mention_stays_beside_the_bots():
    text = f"@{OTHER} asked @{LID}"
    assert own_mention_as_name(text, OWN, "Leaf") == f"@{OTHER} asked Leaf"
    assert own_mention_as_name(text, OWN, "") == f"@{OTHER} asked"


@pytest.mark.parametrize("text, out", [
    pytest.param(f"hi @{LID}, are you there?", "hi, are you there?", id="inside"),
    pytest.param(f"@{LID} are you there?", "are you there?", id="opening"),
    pytest.param(f"tell me  \t@{LID}", "tell me", id="closing"),
    pytest.param(f"one\n@{LID} two", "one\n two", id="after a line break"),
    pytest.param(f"@{LID}", f"@{LID}", id="alone"),
    pytest.param(f" @{LID} ", f" @{LID} ", id="alone between blanks"),
    pytest.param(f"@{LID} @{PHONE}", f"@{LID} @{PHONE}", id="nothing but mentions"),
])
def test_with_no_name_the_mention_goes_and_the_blank_before_it(text, out):
    assert own_mention_as_name(text, OWN, "") == out


def test_an_id_is_read_by_the_one_reader_and_compared_whole():
    text = f"@{LID} and @{PHONE}"
    for own, out in (([f"{LID}:12@lid"], f"Leaf and @{PHONE}"), ([LID], f"Leaf and @{PHONE}"),
                     ([f"+{PHONE}"], f"@{LID} and Leaf"), (["", None, PHONE], f"@{LID} and Leaf")):
        assert own_mention_as_name(text, own, "Leaf") == out
    for nobody in ((), [""], [None], ["@lid"], [LID[:-1]], [f"{PHONE}/{LID}"]):
        assert own_mention_as_name(text, nobody, "Leaf") is text
        assert carries_own_mention(text, nobody) is False
    for wrong in (LID, ""):                                    # its characters would be read as ids
        with pytest.raises(ValueError, match="collection"):
            own_mention_as_name(text, wrong, "Leaf")


def test_a_name_is_written_as_it_is():
    """It is no pattern: what a replacement would expand stays as it was typed."""
    assert own_mention_as_name(f"@{LID}!", OWN, r"\1 \g<0> Leaf") == r"\1 \g<0> Leaf!"
