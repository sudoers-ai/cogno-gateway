"""The storm (:mod:`tests.unit.relay_storm`), counted: whose text arrived where, and what never did.

The six counts are ``a`` an attendant's text read by a contact it was not written for, ``b`` a contact's text
read by an attendant who is not theirs, ``c`` anything in another company, ``d`` what never arrived and nobody
was told of, ``e`` what arrived twice, ``f`` what arrived after the end. The first three are zero. What is left
of the others has a name, and is written in :mod:`cogno_gateway.relay.handoff`.
"""

from collections import Counter

import pytest

from tests.unit.relay_storm import Storm


OUTSIDE = "d: it was ended from outside while it waited"


def seen(storm, letter):
    return {why for why, times in storm.count.items() if times and why.startswith(letter + ":")}


def lines_in_the_log(caplog):
    return sum(r.args[1] for r in caplog.records if "event=relay_lines_not_carried" in r.msg)


@pytest.mark.parametrize("seed", range(4))
def test_nothing_goes_to_somebody_else_and_nobody_is_left_in_silence(seed, caplog):
    storm = Storm(seed, steps=True).run()
    assert storm.count["calls"] > 10_000 and {f"outcome {k}" for k in (
        "none", "client", "agent", "queued", "late", "finished", "already_closed")} <= set(storm.count)
    assert not any(seen(storm, letter) for letter in "abce")
    assert not storm.count["turns in no conversation"] and not storm.count["reminders of somebody who left"]
    assert not storm.count["still waiting"]                         # everybody was heard or given back
    # After the end: only a message that was on its way, and only for as long as one send lasts.
    assert seen(storm, "f") <= {"f: after the end, on its way"} and storm.window < 1.7
    # What never arrived: a doubt is not repeated, and every line that was kept and not carried is in the log.
    refused, ended = "d: the channel refused it", "d: its conversation ended first"
    assert seen(storm, "d") <= {"d: its answer was lost", OUTSIDE, refused, ended}
    assert lines_in_the_log(caplog) == storm.count[refused] + storm.count[ended]


@pytest.mark.parametrize("seed", range(5, 8))
def test_a_process_that_dies_gives_nothing_to_somebody_else(seed):
    """What it leaves open: the lines it had in hand, which stay in the store. The conversation goes on."""
    storm = Storm(seed, dies=0.002, steps=True).run()
    assert storm.count["deaths"] > 10 and not any(seen(storm, letter) for letter in "abce")
    assert not storm.count["still waiting"] and "f: after the end, BEYOND" not in storm.count
    assert seen(storm, "d") <= {"d: its answer was lost", OUTSIDE, "d: the channel refused it",
                                "d: its conversation ended first", "d: its process died"}


def test_a_margin_as_long_as_the_way_keeps_a_message_from_the_next_contact():
    """Written before the notice was read, and there after it. The host takes the time of the way off the
    moment a message arrived, and then it is as if it had arrived when it was written."""
    without = with_it = Counter()
    for seed in range(2):
        without = without + Storm(seed, on_the_way=4.0).run().count
        with_it = with_it + Storm(seed, on_the_way=4.0, margin=5.0).run().count
    assert sum(n for why, n in without.items() if why.startswith("a:")) > 0
    assert not [why for why in with_it if why.startswith("a:")]


def test_the_same_seed_is_the_same_storm():
    one, two = [Storm(3, seconds=200, dies=0.002, steps=True).run() for _ in range(2)]
    assert one.count == two.count and one.window == two.window
