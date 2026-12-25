"""Many conversations at once, in two companies: each message reaches the one it was written to, once."""

import pytest

from tests.unit.relay_load import Load


@pytest.mark.parametrize("seed", range(8))
async def test_every_message_goes_to_the_one_it_was_written_to(seed, caplog):
    load = await Load(seed).run()
    kinds = {outcome.kind for outcome in load.outcomes.values()}
    assert {"none", "client", "agent", "queued", "late"} <= kinds                   # it did get crowded
    assert load.calls > 3000 and len(load.outcomes) == len(load.meant) > 300
    assert (load.crossed, load.wrong, load.ended_wrong) == ([], [], [])
    assert (load.repeated(), load.lost(), load.cut_short) == ([], [], [])
    # What a contact wrote while waiting and did not reach the attendant is said, line by line, in the log.
    said = [r.args[1] for r in caplog.records if "event=relay_lines_not_carried" in r.msg]
    assert sum(said) == len(load.not_carried()) > 0
    # After the goodbye: only what was already on its way when the conversation ended (the module's window).
    assert load.after_end == []


async def test_every_ending_and_every_calling_is_announced_once():
    for seed in range(8, 12):
        said = (await Load(seed).run()).notices
        assert said["promoted"] == said["row called"] - said["row given up"] > 0
        assert said["finished_agent"] == said["row finished"] + said["row given up"] > 0
        assert said["idle_agent"] == said["row expired_idle"] > 0


async def test_the_same_seed_is_the_same_run():
    one, two = await Load(3, rounds=8).run(), await Load(3, rounds=8).run()
    assert (one.calls, one.notices, dict(one.arrived)) == (two.calls, two.notices, dict(two.arrived))
