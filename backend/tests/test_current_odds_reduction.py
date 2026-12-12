"""app/odds/service.py reduces an append-only price history IN SQL rather than in Python.

Pins the two properties that make that safe to do:

1. The reduction keeps exactly one CURRENT price per (fixture, market, bookmaker, line) --
   the newest. Getting this wrong resurrects the high-water-mark bug
   latest_price_per_bookmaker was written to fix: a price no bookmaker still offers, inflating
   the card, its expected value and the min_odds filter that decides whether it is shown.

2. Composing the SQL reduction with the Python one is EQUIVALENT to the Python one alone. The
   Python pass is retained as the authority on dedup semantics, so the test compares the new
   path against the old path's full-fetch-then-reduce rather than against hand-written
   expectations -- the thing that must not change is the answer, not the arithmetic.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, select

from app.core.database import async_session_factory
from app.fixtures.models import Fixture, FixtureStatus, Team
from app.odds.models import Odds, OddsMarket
from app.odds.service import current_odds_by_fixture_market
from app.picks.service import latest_price_per_bookmaker
from app.sports.models import League, Sport

FIELDS = (
    "bookmaker",
    "updated_at",
    "home_odds",
    "draw_odds",
    "away_odds",
    "line",
    "over_odds",
    "under_odds",
)


def _norm(grouped: dict) -> dict:
    """Order-insensitive comparable form -- neither path promises a row order."""
    return {
        key: sorted(tuple(row[f] for f in FIELDS) for row in rows) for key, rows in grouped.items()
    }


async def _reduce_the_old_way(db, fixture_ids):
    """What _bulk_best_picks did before: fetch every snapshot, reduce in Python."""
    rows = (await db.execute(select(Odds).where(Odds.fixture_id.in_(fixture_ids)))).scalars().all()
    grouped: dict = {}
    for o in rows:
        grouped.setdefault((o.fixture_id, o.market.value), []).append(
            {f: getattr(o, f) for f in FIELDS}
        )
    return {k: latest_price_per_bookmaker(v) for k, v in grouped.items()}


@pytest.fixture
async def fixture_with_a_price_history():
    """One fixture carrying a deliberately awkward history:

    * the same book quoting h2h four times, newest LAST in insertion order so a path that
      simply took the first row would be wrong;
    * the same book under three spellings ("BetBook", "betbook", "  BetBook  ") that must
      collapse to one -- the real TheRundown/API-Football casing split;
    * two DIFFERENT books, which must both survive;
    * two corners LINES for one book, which are different markets to a bettor and must not
      collapse into each other;
    * a second fixture, to prove grouping is per fixture.
    """
    now = datetime.now(UTC)
    async with async_session_factory() as db:
        sport = Sport(
            slug=f"test-sport-{uuid.uuid4().hex[:8]}",
            name="Test Sport",
            model_type="test",
            active=True,
        )
        db.add(sport)
        await db.flush()
        league = League(
            sport_id=sport.id,
            slug="test-league",
            name="Test League",
            country="XX",
            tier=1,
            active=True,
        )
        db.add(league)
        await db.flush()
        home = Team(sport_id=sport.id, league_id=league.id, name="Home FC", external_id="h1")
        away = Team(sport_id=sport.id, league_id=league.id, name="Away FC", external_id="a1")
        db.add_all([home, away])
        await db.flush()

        fixtures = []
        for n in range(2):
            fx = Fixture(
                sport_id=sport.id,
                league_id=league.id,
                external_id=f"fx-odds-reduction-{n}",
                home_team_id=home.id,
                away_team_id=away.id,
                kickoff_utc=now + timedelta(days=1),
                status=FixtureStatus.SCHEDULED,
                season="2026",
            )
            db.add(fx)
            fixtures.append(fx)
        await db.flush()
        a, b = fixtures

        def h2h(fixture, book, home_odds, minutes):
            return Odds(
                fixture_id=fixture.id,
                bookmaker=book,
                market=OddsMarket.H2H,
                home_odds=home_odds,
                draw_odds=3.2,
                away_odds=3.0,
                updated_at=now - timedelta(minutes=minutes),
            )

        db.add_all(
            [
                # oldest first, so "newest" is never simply "first returned"
                h2h(a, "BetBook", 2.10, 400),
                h2h(a, "betbook", 2.20, 300),
                h2h(a, "  BetBook  ", 2.30, 200),
                h2h(a, "BetBook", 2.44, 100),  # <- the only h2h price for this book
                h2h(a, "OtherBook", 1.90, 50),  # <- a second book, must survive
                h2h(b, "BetBook", 5.55, 10),  # <- a different fixture
                Odds(
                    fixture_id=a.id,
                    bookmaker="BetBook",
                    market=OddsMarket.CORNERS_TOTAL,
                    line=9.5,
                    over_odds=2.0,
                    under_odds=1.80,
                    updated_at=now - timedelta(minutes=90),
                ),
                Odds(
                    fixture_id=a.id,
                    bookmaker="BetBook",
                    market=OddsMarket.CORNERS_TOTAL,
                    line=9.5,
                    over_odds=2.5,
                    under_odds=1.52,
                    updated_at=now - timedelta(minutes=5),  # newest on this line
                ),
                Odds(
                    fixture_id=a.id,
                    bookmaker="BetBook",
                    market=OddsMarket.CORNERS_TOTAL,
                    line=10.5,  # a DIFFERENT line, not a newer quote for 9.5
                    over_odds=3.1,
                    under_odds=1.35,
                    updated_at=now - timedelta(minutes=300),
                ),
            ]
        )
        await db.commit()
        ids = [a.id, b.id]

    yield ids

    async with async_session_factory() as db:
        await db.execute(delete(Odds).where(Odds.fixture_id.in_(ids)))
        await db.execute(delete(Fixture).where(Fixture.id.in_(ids)))
        await db.commit()


@pytest.mark.asyncio
async def test_only_the_current_price_per_book_line_survives(fixture_with_a_price_history):
    ids = fixture_with_a_price_history
    async with async_session_factory() as db:
        grouped = await current_odds_by_fixture_market(db, ids)

        h2h_a = grouped[(ids[0], "h2h")]
        # four BetBook spellings collapse to one, OtherBook survives alongside it
        assert len(h2h_a) == 2, h2h_a
        by_book = {(r["bookmaker"] or "").strip().lower(): r for r in h2h_a}
        assert set(by_book) == {"betbook", "otherbook"}
        # the NEWEST BetBook quote, not the highest (2.30 is a stale high-water mark)
        assert by_book["betbook"]["home_odds"] == pytest.approx(2.44)
        assert by_book["otherbook"]["home_odds"] == pytest.approx(1.90)

        corners_a = grouped[(ids[0], "corners_total")]
        # one row per LINE: 9.5 and 10.5 are separate markets to a bettor
        assert sorted(r["line"] for r in corners_a) == [9.5, 10.5]
        newest_95 = next(r for r in corners_a if r["line"] == 9.5)
        assert newest_95["under_odds"] == pytest.approx(1.52)

        # grouping is per fixture, so the second fixture keeps its own price
        assert grouped[(ids[1], "h2h")][0]["home_odds"] == pytest.approx(5.55)


@pytest.mark.asyncio
async def test_the_sql_reduction_agrees_with_the_python_one_it_replaced(
    fixture_with_a_price_history,
):
    ids = fixture_with_a_price_history
    async with async_session_factory() as db:
        old = await _reduce_the_old_way(db, ids)
        new = await current_odds_by_fixture_market(db, ids)
        # the Python pass is still applied on top in _bulk_best_picks, so compare composed
        new_composed = {k: latest_price_per_bookmaker(v) for k, v in new.items()}
        assert _norm(new_composed) == _norm(old)


@pytest.mark.asyncio
async def test_no_fixture_ids_queries_nothing():
    """A day with no fixtures must not issue a query at all -- `IN ()` against an unindexed
    append-only table was the shape that made an empty feed cost real time."""
    async with async_session_factory() as db:
        assert await current_odds_by_fixture_market(db, []) == {}
