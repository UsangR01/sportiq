"""The fixture-detail screen's provider-backed panels cannot hold the whole request.

The H2H panel makes SEVEN sequential provider calls for a football fixture (one
/fixtures/headtohead plus one /fixtures/statistics per averaged meeting, plus the fixture's own
stats), each carrying its own 15s httpx timeout. A per-call timeout cannot bound a per-request
total, so one struggling provider could hold a user's detail request for ~105 seconds.

Pins three properties:

1. A hanging panel is ABANDONED, and the page still renders from our own database. Losing a
   panel is a real cost; losing the screen is a different order of problem.
2. The budget is SHARED across both panels, so a slow first panel cannot be followed by a full
   fresh allowance for the second. What a user suffers is the total.
3. A panel that runs out of budget is LOGGED AT WARNING. A panel that silently stops appearing
   is indistinguishable from a provider legitimately having no data for that fixture, which is
   a normal state -- the log line is the only thing that tells them apart.
"""

import asyncio
import logging

import pytest

from app.fixtures import router as fixtures_router


@pytest.fixture
def short_budget(monkeypatch):
    """A real budget, just small enough to assert against without a slow test."""
    monkeypatch.setattr(fixtures_router, "PANEL_BUDGET_SECONDS", 0.25)
    return 0.25


@pytest.mark.asyncio
async def test_a_hanging_panel_is_abandoned_rather_than_awaited(short_budget):
    started = asyncio.Event()

    async def never_returns(_panel_db):
        started.set()
        await asyncio.sleep(30)  # a provider that has stopped answering
        return "this should never be reached"

    loop_start = fixtures_router.time.monotonic()
    result = await fixtures_router._panel_within_budget(
        never_returns,
        default=None,
        label="head_to_head",
        fixture_id="fx-1",
        deadline=fixtures_router.time.monotonic() + short_budget,
    )
    elapsed = fixtures_router.time.monotonic() - loop_start

    assert started.is_set(), "the panel should have been started, not skipped"
    assert result is None, "a timed-out panel must fall back to its default"
    assert elapsed < 5, f"gave up after {elapsed:.2f}s -- the budget did not bite"


@pytest.mark.asyncio
async def test_the_default_is_the_panels_own_empty_shape(short_budget):
    """head_to_head degrades to None and match_stats to [] -- the shapes FixtureDetail expects
    when a provider simply has nothing, so a timeout renders as 'no panel' rather than a 500."""

    async def hangs(_panel_db):
        await asyncio.sleep(30)

    for default in (None, []):
        got = await fixtures_router._panel_within_budget(
            hangs,
            default=default,
            label="match_stats",
            fixture_id="fx-2",
            deadline=fixtures_router.time.monotonic() + short_budget,
        )
        assert got == default or (got is None and default is None)


@pytest.mark.asyncio
async def test_the_budget_is_shared_so_the_second_panel_inherits_what_is_left():
    """A deadline already in the past must not start the panel at all. This is what makes the
    budget a TOTAL: the second call receives the same deadline object, not a new allowance."""
    was_called = False

    async def should_not_run(_panel_db):
        nonlocal was_called
        was_called = True

    result = await fixtures_router._panel_within_budget(
        should_not_run,
        default=[],
        label="match_stats",
        fixture_id="fx-3",
        deadline=fixtures_router.time.monotonic() - 1.0,  # budget already spent
    )

    assert result == []
    assert not was_called, "no budget left must mean the provider is not called at all"


@pytest.mark.asyncio
async def test_giving_up_is_logged_at_warning(short_budget, caplog):
    async def hangs(_panel_db):
        await asyncio.sleep(30)

    with caplog.at_level(logging.WARNING, logger=fixtures_router.logger.name):
        await fixtures_router._panel_within_budget(
            hangs,
            default=None,
            label="head_to_head",
            fixture_id="fx-4",
            deadline=fixtures_router.time.monotonic() + short_budget,
        )

    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert warnings, "a silently dropped panel is indistinguishable from an empty one"
    assert any("timed_out" in r.message for r in warnings), [r.message for r in warnings]


@pytest.mark.asyncio
async def test_an_exhausted_budget_is_also_logged(caplog):
    async def should_not_run(_panel_db):
        return "x"

    with caplog.at_level(logging.WARNING, logger=fixtures_router.logger.name):
        await fixtures_router._panel_within_budget(
            should_not_run,
            default=None,
            label="match_stats",
            fixture_id="fx-5",
            deadline=fixtures_router.time.monotonic() - 1.0,
        )

    assert any("no_budget_left" in r.message for r in caplog.records)
