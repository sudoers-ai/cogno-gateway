"""A vote in the poll's own words, or no vote: never an option nobody chose."""

from types import SimpleNamespace as Answer

import pytest

from cogno_gateway.ingress.votes import canonical_vote, canonical_vote_by_index

OPTIONS = ("Tea", "Coffee ", "Hot milk")


def host_search(query, entries, said=""):
    """A host's rule: the same words, whatever their case and the spaces around them."""
    hits = [i for i, label in entries if label.strip().casefold() == query.strip().casefold()]
    return Answer(outcome="sure" if len(hits) == 1 else "none",
                  chosen=Answer(id=hits[0]) if len(hits) == 1 else None, options=())


def test_a_name_to_the_letter_is_that_option():
    assert canonical_vote(OPTIONS, ("Hot milk", "Tea")) == ("Hot milk", "Tea")


@pytest.mark.parametrize("name", ["tea", " Tea", "Coffee", "Te", "Juice", "", None, 3])
def test_without_a_search_only_the_exact_name_counts(name):
    assert canonical_vote(OPTIONS, (name,)) is None
    assert canonical_vote(OPTIONS, ("Tea", name)) is None          # read whole, or not at all


def test_the_hosts_search_decides_what_else_is_the_same_name():
    assert canonical_vote(OPTIONS, ("TEA", " coffee"), search_name=host_search) == ("Tea", "Coffee ")
    assert canonical_vote(OPTIONS, ("tea", "Juice"), search_name=host_search) is None


def test_the_exact_option_wins_over_its_twin():
    twins = ("Yes", "yes")
    assert canonical_vote(twins, ("Yes",), search_name=host_search) == ("Yes",)
    assert canonical_vote(twins, ("yes",), search_name=host_search) == ("yes",)
    assert canonical_vote(twins, ("YES",), search_name=host_search) is None


def test_an_option_counts_once_however_many_times_it_is_named():
    assert canonical_vote(OPTIONS, ("Tea", "Tea", "Tea")) == ("Tea",)
    assert canonical_vote(OPTIONS, ("Hot milk", "Tea", "Hot milk")) == ("Hot milk", "Tea")
    assert canonical_vote(OPTIONS, ("tea", "Tea", " TEA "), search_name=host_search) == ("Tea",)
    assert canonical_vote_by_index(OPTIONS, (2, 0, 2, 2)) == ("Hot milk", "Tea")
    assert canonical_vote_by_index(("Yes", "Yes"), (0, 1)) == ("Yes",)       # a tally counts by the text


def test_the_search_is_asked_with_the_options_and_only_when_needed():
    asked = []

    def search(query, entries, said="unset"):
        asked.append((query, entries, said))
        return Answer(outcome="none", chosen=None)

    assert canonical_vote(OPTIONS, ("Tea", "tea"), search_name=search) is None
    assert asked == [("tea", [("0", "Tea"), ("1", "Coffee "), ("2", "Hot milk")], "")]


def _raises(*_, **__):
    raise RuntimeError


@pytest.mark.parametrize("search", [
    _raises,
    lambda q, e, said: Answer(outcome="ask", chosen=Answer(id="0")),
    lambda q, e, said: Answer(outcome="sure", chosen=None),
    lambda q, e, said: Answer(outcome="sure", chosen=Answer(id="9")),
    lambda q, e, said: None,
], ids=["raises", "not sure", "nothing chosen", "an id it was not given", "no answer"])
def test_anything_but_a_sure_answer_is_a_vote_not_read(search):
    assert canonical_vote(OPTIONS, ("tea",), search_name=search) is None


def test_what_is_no_text_is_not_searched():
    def always(query, entries, said=""):
        return Answer(outcome="sure", chosen=Answer(id="0"))

    assert canonical_vote(OPTIONS, ("anything",), search_name=always) == ("Tea",)
    for name in (3, None, b"Tea"):
        assert canonical_vote(OPTIONS, (name,), search_name=always) is None


def test_nothing_chosen_is_not_read():
    assert canonical_vote(OPTIONS, None) is canonical_vote(OPTIONS, ()) is None
    assert canonical_vote_by_index(OPTIONS, None) is canonical_vote_by_index(OPTIONS, ()) is None


def test_votes_by_index_keep_the_voters_order():
    assert canonical_vote_by_index(OPTIONS, (2, 0)) == ("Hot milk", "Tea")


@pytest.mark.parametrize("index", [-1, 3, 10**5000, True, 1.0, "1", None, float("nan")],
                         ids=["negative", "past the end", "huge", "bool", "float", "text", "none", "nan"])
def test_an_index_outside_the_poll_is_a_vote_not_read(index):
    assert canonical_vote_by_index(OPTIONS, (0, index)) is None
