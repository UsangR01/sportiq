"""Reading CURRENT prices out of an append-only odds table.

`odds` is append-only by design (TDD §2.1): every ingest run adds a snapshot rather than
updating one, so a fixture accumulates its whole price history. Measured on the dev database:
up to **3,251 rows on a single fixture**, and **120,817 rows across one 50-fixture feed page**.

Loading all of that into Python and reducing it there with `latest_price_per_bookmaker` cost
2.8-4.4s per feed render locally, which is most of the reason `GET /fixtures` took ~8s in
production *even for a single fixture* -- the cost is the price history, not the fixture count,
which is exactly why the latency curve was flat (0.36s empty, 8.5s for one fixture, 15.0s for
200). A response cache would have hidden that on repeat views while every newly-browsed day
still paid it.

`latest_price_per_bookmaker` IS STILL APPLIED on top of this, deliberately, and that is what
makes the change safe rather than merely faster:

    SQL groups by   (fixture_id, market, lower(btrim(bookmaker)), line)
    Python groups by (fixture_id, market, bookmaker.strip().lower(), line)

Python's `str.strip()` removes all Unicode whitespace while `btrim` here removes a named set,
so Python's normalisation is equal-or-coarser and SQL's grouping is equal-or-finer. SQL
therefore never merges two prices that Python would keep apart. And the newest row of a coarse
Python group is also the newest row of whichever fine SQL group contains it, so it always
survives the SQL pass. Composing the two is equivalent to running Python alone -- over a few
hundred rows instead of a hundred thousand. Verified on the real dev data: 370,513 snapshots
across 391 fixtures reduce to 22,009 rows, byte-identical to the all-Python result over all
1,214 (fixture, market) groups.

WHAT THE PYTHON PASS DOES *NOT* COVER, because it is tempting to read it as a blanket safety
net and it is not: it can only re-collapse groups SQL left too fine. It cannot repair a wrong
WINNER, because a row SQL discarded never reaches it -- reversing the ORDER BY below makes the
feed serve stale prices and the Python pass is powerless to notice. That property is held by
test_current_odds_reduction.py's equivalence test instead, which was confirmed to fail against
exactly that mutation rather than assumed to.

One deliberate behaviour change: when two snapshots share the same `updated_at`, the winner is
now `id DESC` rather than whichever row the database happened to return first. The old
behaviour was arbitrary (the query carried no ORDER BY), so this makes a previously
unspecified case deterministic.
"""

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.odds.models import Odds

# The columns the feed actually reads off each surviving row.
#
# The query below selects the ORM ENTITY rather than just these, deliberately: narrowing it was
# measured and does not pay. The remaining cost is the SORT `DISTINCT ON` requires over all
# 120,817 snapshots, not the bytes carried through it -- an in-memory sort (work_mem 64MB,
# quicksort) runs 443ms against 466ms for one spilling 12MB to disk, a 5% difference. Dropping
# a couple of columns cannot move that, and selecting the entity keeps the rows usable as ORM
# objects for any future caller.
_ODDS_FIELDS = (
    "bookmaker",
    "updated_at",
    "home_odds",
    "draw_odds",
    "away_odds",
    "line",
    "over_odds",
    "under_odds",
)


def _bookmaker_key():
    """TheRundown writes "draftkings" and API-Football "Draftkings"; a trailing space has also
    been seen. Normalised here so the same book cannot survive twice."""
    return func.lower(func.btrim(Odds.bookmaker, " \t\n\r"))


def current_odds_statement(fixture_ids: list):
    key = _bookmaker_key()
    return (
        select(Odds)
        .where(Odds.fixture_id.in_(fixture_ids))
        .distinct(Odds.fixture_id, Odds.market, key, Odds.line)
        .order_by(
            Odds.fixture_id,
            Odds.market,
            key,
            Odds.line,
            # `updated_at` is NOT NULL in the model, so nullslast() is defensive rather than
            # load-bearing -- it keeps the ordering aligned with latest_price_per_bookmaker's
            # documented "an untimed price is still a real quote" rule if that ever changes.
            Odds.updated_at.desc().nullslast(),
            Odds.id.desc(),
        )
    )


async def current_odds_by_fixture_market(
    db: AsyncSession, fixture_ids: list
) -> dict[tuple, list[dict]]:
    """One current price per (fixture, market, bookmaker, line), grouped the way the feed reads
    it: keyed by `(fixture_id, market_value)` where market_value is the DB's own enum value
    ("h2h"/"double_chance"/"total"/"corners_total"), NOT the client-facing "goals_total" label.
    """
    if not fixture_ids:
        return {}
    rows = (await db.execute(current_odds_statement(fixture_ids))).scalars().all()
    grouped: dict[tuple, list[dict]] = {}
    for o in rows:
        grouped.setdefault((o.fixture_id, o.market.value), []).append(
            {field: getattr(o, field) for field in _ODDS_FIELDS}
        )
    return grouped


# WHAT IS LEFT, and it is a data problem rather than a query one: 370,513 snapshots reduce to
# 22,009 current prices, so 94% of the table is superseded history. One fixture carries 3,251
# rows. Sorting that is the whole of the remaining ~466ms, and no index removes it (an
# expression index matching the DISTINCT ON order was built and measured: the planner still
# prefers a bitmap scan plus sort, because selecting whole rows rules out an index-only scan).
# The lever is retention on `odds` -- which is a deletion policy, and so a decision to take
# deliberately rather than a performance tweak to slip in.
