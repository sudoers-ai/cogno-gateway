"""A contact passed to the sales team: the first to take it holds it."""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from cogno_gateway.relay.records import (TAKE_ALREADY, TAKE_NOT_FOUND, TAKE_OK, TAKE_OUTCOMES,
                                         InMemorySalesHandoffStore, SalesHandoff, SalesHandoffStore)


def passed(id="h-1", tenant="acme", contact="contact-7", **more):
    return SalesHandoff(tenant_id=tenant, id=id, contact_id=contact, **more)


async def test_the_first_to_take_it_holds_it():
    store = InMemorySalesHandoffStore()
    assert isinstance(store, SalesHandoffStore)
    await store.record(passed())
    answers = await asyncio.gather(*(store.take("acme", "h-1", taken_by=w) for w in ("Quill", "Sable")))
    assert answers == [(TAKE_OK, "Quill"), (TAKE_ALREADY, "Quill")]
    assert {a[0] for a in answers} <= set(TAKE_OUTCOMES)
    (row,) = await store.list("acme")
    assert row.taken_by == "Quill" and row.taken_at is not None


async def test_another_company_neither_takes_nor_sees_it():
    store = InMemorySalesHandoffStore()
    await store.record(passed())
    assert await store.take("other", "h-1", taken_by="Quill") == (TAKE_NOT_FOUND, "")
    assert await store.list("other") == []
    (row,) = await store.list("acme")
    assert row.taken_by is None and row.taken_at is None


async def test_the_same_id_twice_never_undoes_a_take():
    store = InMemorySalesHandoffStore()
    await store.record(passed())
    await store.take("acme", "h-1", taken_by="Quill")
    with pytest.raises(ValueError):
        await store.record(passed())
    assert await store.take("acme", "h-1", taken_by="Sable") == (TAKE_ALREADY, "Quill")
    await store.record(passed(tenant="other"))                       # the id is of the company


async def test_blank_is_nobody():
    store = InMemorySalesHandoffStore()
    for bad in (passed(id=""), passed(tenant="  "), passed(contact="")):
        with pytest.raises(ValueError):
            await store.record(bad)
    await store.record(passed())
    for nobody in ("", "   ", None):
        with pytest.raises(ValueError):
            await store.take("acme", "h-1", taken_by=nobody)
    assert await store.take("acme", "h-1", taken_by="Quill") == (TAKE_OK, "Quill")


async def test_the_list_is_the_most_recent_first_and_bounded():
    store, day = InMemorySalesHandoffStore(), datetime(2031, 1, 1, tzinfo=timezone.utc)
    for n in range(4):
        await store.record(passed(id=f"h-{n}", created_at=day + timedelta(days=n)))
    await store.record(passed(id="naive", created_at=datetime(2031, 1, 2, 12)))
    assert [h.id for h in await store.list("acme")] == ["h-3", "h-2", "naive", "h-1", "h-0"]
    assert [h.id for h in await store.list("acme", limit=2)] == ["h-3", "h-2"]
    assert await store.list("acme", limit=0) == [] and await store.list("acme", limit=-1) == []
    assert len(await store.list("acme", limit=10 ** 9)) == 5
    for limit in (True, None, 1.5, "3"):
        with pytest.raises(ValueError):
            await store.list("acme", limit=limit)


async def test_a_row_is_dated_and_shows_no_person():
    store = InMemorySalesHandoffStore()
    await store.record(passed(notice_message_id="provider-id"))
    (row,) = await store.list("acme")
    assert row.created_at is not None and row.created_at.tzinfo is not None
    await store.take("acme", "h-1", taken_by="Quill")
    (row,) = await store.list("acme")
    assert not any(w in repr(row) for w in ("contact-7", "Quill", "provider-id"))


async def test_a_page_has_a_ceiling():
    store = InMemorySalesHandoffStore()
    for n in range(1001):
        await store.record(passed(id=f"h-{n}"))
    assert len(await store.list("acme", limit=5000)) == 1000
