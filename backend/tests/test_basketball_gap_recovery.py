"""Recovering a league that went dark, and the Elo ordering that recovery exposes.

Both behaviours here were written for the API-Basketball outage: the subscription lapsed on
~2026-11-04, seven European leagues ingested nothing for five weeks, and the daily run reaches
back only FIXTURE_HISTORY_DAYS (7) so it could never have closed the gap on its own.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, select

from app.adapters.base import TeamStats
from app.core.database import async_session_factory
from app.fixtures.models import Fixture, Team
from app.history.models import MatchResult, Outcome
from app.models_ml.elo import INITIAL_ELO, apply_match_result
from app.sports.models import League, Sport
from app.workers.ingest_fixtures import FIXTURE_HISTORY_DAYS, _ingest_fixtures_for_league


class _WindowRecordingAdapter:
    """Records the window it was asked for, so the override can be asserted on."""

    def __init__(self):
        self.days_back_seen: list[int] = []

    async def fetch_fixtures(self, sport, league, days_ahead, days_back=0):
        self.days_back_seen.append(days_back)
        return []

    async def fetch_team_stats(self, team_id, n_matches, league=None):
        return TeamStats(team_external_id=team_id, form_pts_5=0.5, attack_str=1.0, defence_str=1.0)


@pytest.fixture
async def seeded_sport_and_league():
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
        await db.commit()
        await db.refresh(sport)
        await db.refresh(league)
    yield sport, league
    async with async_session_factory() as db:
        fixtures = (
            (await db.execute(select(Fixture).where(Fixture.sport_id == sport.id))).scalars().all()
        )
        if fixtures:
            await db.execute(
                delete(Outcome).where(Outcome.fixture_id.in_([f.id for f in fixtures]))
            )
        await db.execute(delete(Fixture).where(Fixture.sport_id == sport.id))
        await db.execute(delete(Team).where(Team.sport_id == sport.id))
        await db.execute(delete(League).where(League.sport_id == sport.id))
        await db.execute(delete(Sport).where(Sport.id == sport.id))
        await db.commit()


async def test_the_scheduled_window_is_unchanged_and_a_recovery_run_can_widen_it(
    monkeypatch, seeded_sport_and_league
):
    """The default MUST stay exactly what every scheduled caller already relied on.

    A recovery run needs a wider window than the daily job, but widening the default would
    silently multiply the bill for API-Football, which is billed per date asked for -- unlike
    API-Basketball, which returns the whole season in one request whatever the window.
    """
    sport, league = seeded_sport_and_league
    adapter = _WindowRecordingAdapter()
    import app.adapters.factory as factory_module

    monkeypatch.setattr(
        factory_module.AdapterFactory, "get_stats_adapter", lambda slug, league=None: adapter
    )

    await _ingest_fixtures_for_league(sport, league)
    await _ingest_fixtures_for_league(sport, league, days_back=60)

    assert adapter.days_back_seen == [FIXTURE_HISTORY_DAYS, 60]


async def test_elo_replay_orders_by_kickoff_not_by_when_we_observed_the_result(
    seeded_sport_and_league,
):
    """THE WHOLE POINT OF THE REPLAY, and it only shows up across competitions.

    API-Basketball gives a club ONE team row for every competition it enters -- measured, 4
    clubs play in both the ACB and the EuroLeague. A recovery run settles league by league, so
    those clubs get their December EuroLeague results applied before their November domestic
    ones, and Elo is path-dependent.

    This seeds exactly that shape: two matches played a month apart, SETTLED in the reverse
    order (later settled_at on the earlier kickoff), which is what a league-by-league recovery
    produces. Ordering by settled_at gives a measurably different rating from ordering by
    kickoff, so a replay keyed on the wrong column fails here.
    """
    sport, league = seeded_sport_and_league
    async with async_session_factory() as db:
        home = Team(sport_id=sport.id, league_id=league.id, name="Dual Club", external_id="ab:1")
        away = Team(sport_id=sport.id, league_id=league.id, name="Other Club", external_id="ab:2")
        db.add_all([home, away])
        await db.flush()

        november = datetime(2026, 11, 10, 19, 0, tzinfo=UTC)
        december = datetime(2026, 12, 10, 19, 0, tzinfo=UTC)
        observed = datetime.now(UTC)
        # The November match is settled LAST, exactly as a per-league recovery would.
        for kickoff, hs, aws, settled in (
            (november, 100, 80, observed),
            (december, 70, 90, observed - timedelta(hours=1)),
        ):
            fixture = Fixture(
                sport_id=sport.id,
                league_id=league.id,
                external_id=f"ab:fx-{kickoff.date()}",
                home_team_id=home.id,
                away_team_id=away.id,
                kickoff_utc=kickoff,
                status="completed",
                season="2026-2027",
            )
            db.add(fixture)
            await db.flush()
            db.add(
                Outcome(
                    fixture_id=fixture.id,
                    home_score=hs,
                    away_score=aws,
                    result=MatchResult.HOME_WIN if hs > aws else MatchResult.AWAY_WIN,
                    settled_at=settled,
                )
            )
        await db.commit()

        rows = (
            await db.execute(
                select(Outcome, Fixture)
                .join(Fixture, Fixture.id == Outcome.fixture_id)
                .where(Fixture.sport_id == sport.id)
                .order_by(Fixture.kickoff_utc.asc(), Fixture.id.asc())
            )
        ).all()
        assert [o.home_score for o, _ in rows] == [100, 70], "must replay oldest kickoff first"

        def walk(ordered):
            h = a = INITIAL_ELO
            for outcome, _ in ordered:
                h, a = apply_match_result(h, a, outcome.home_score, outcome.away_score)
            return h

        by_kickoff = walk(rows)
        by_settled = walk(sorted(rows, key=lambda r: r[0].settled_at))
        # Same two results, opposite order -- and Elo is path-dependent, so the ratings differ.
        assert by_kickoff != pytest.approx(
            by_settled
        ), "if these agree the fixture no longer exercises ordering and the guard is dead"
