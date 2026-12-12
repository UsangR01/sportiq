"""Recover the European basketball leagues after the API-Basketball subscription lapsed.

WHAT HAPPENED: the plan fell back to Free on ~2026-11-04, and Free refuses every current season
("Free plans do not have access to this season, try from 2022 to 2024"). All seven European
leagues therefore ingested nothing for five weeks while the app went on listing them.

WHY THE DAILY RUN CANNOT FIX IT: ingest_fixtures.FIXTURE_HISTORY_DAYS is 7, so the scheduled
job reaches back one week. Everything older would stay missing permanently -- measured against
the provider on 2026-12-12, 322 fixtures in 1 Nov - 12 Dec, 304 of them played.

AND THE DAMAGE IS NOT ONLY MISSING ROWS. Fixtures ingested before the lapse never received a
result, so ingest_live_scores._mark_abandoned_fixtures correctly retired them as POSTPONED --
58 real, played matches currently sit on the feed as called off. Re-ingesting fixes that by
itself: the update branch sets status straight from the payload.

FREE FOR THIS PROVIDER, which is the only reason the window can be this wide.
APIBasketballAdapter.fetch_fixtures pulls the WHOLE SEASON in one request and filters
client-side, so --days-back 60 costs exactly the same as the daily run's 7: one call per league.
Do not copy this to football, which is queried by date range and bills per day asked for.

ELO IS NOT FINISHED WHEN THIS IS. Settlement applies Elo per league, in league order, and
API-Basketball gives a club ONE team row across every competition it enters -- 4 clubs play in
both the ACB and the EuroLeague, 2 in both Lega A and the EuroLeague. Replaying league by league
applies their December EuroLeague games before their November domestic ones, and Elo is
path-dependent. So ALWAYS FOLLOW THIS WITH:

    PYTHONPATH=. python scripts/replay_elo.py --sport nba --confirm

Dry run by default: it reports the gap per league without writing anything.

    PYTHONPATH=. python scripts/backfill_basketball_gap.py
    PYTHONPATH=. python scripts/backfill_basketball_gap.py --confirm
"""

import argparse
import asyncio
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(BACKEND_DIR / ".env")

from sqlalchemy import func, select  # noqa: E402

from app.adapters.api_basketball import BASKETBALL_LEAGUE_IDS  # noqa: E402
from app.core.database import async_session_factory  # noqa: E402
from app.fixtures.models import Fixture, FixtureStatus  # noqa: E402
from app.sports.models import League, Sport  # noqa: E402
from app.workers.ingest_fixtures import _ingest_fixtures_for_league  # noqa: E402

# Comfortably past the ~5-week outage, and free: see the module docstring.
DEFAULT_DAYS_BACK = 60


async def _counts(db, sport_id, league_id, since) -> tuple[int, int]:
    """(completed, postponed) we currently hold for this league since `since`."""
    stmt = (
        select(Fixture.status, func.count())
        .where(
            Fixture.sport_id == sport_id,
            Fixture.league_id == league_id,
            Fixture.kickoff_utc >= since,
        )
        .group_by(Fixture.status)
    )
    by_status = {row[0]: row[1] for row in (await db.execute(stmt)).all()}
    return by_status.get(FixtureStatus.COMPLETED, 0), by_status.get(FixtureStatus.POSTPONED, 0)


async def run(days_back: int, confirm: bool) -> int:
    since = datetime.now(UTC) - timedelta(days=days_back)
    async with async_session_factory() as db:
        sport = (await db.execute(select(Sport).where(Sport.slug == "nba"))).scalar_one_or_none()
        if sport is None:
            print("no Sport with slug 'nba' -- run scripts/seed_sports.py first")
            return 1
        leagues = (
            (
                await db.execute(
                    select(League).where(
                        League.sport_id == sport.id,
                        League.slug.in_(sorted(BASKETBALL_LEAGUE_IDS)),
                    )
                )
            )
            .scalars()
            .all()
        )
        missing = sorted(set(BASKETBALL_LEAGUE_IDS) - {lg.slug for lg in leagues})
        if missing:
            print(f"WARNING: no League row for {missing} -- they will not be backfilled")

        print(f"window: last {days_back} days (since {since.date()})\n")
        print(f"{'league':<14} {'completed':>10} {'postponed':>10}   (before)")
        before = {}
        for lg in leagues:
            before[lg.slug] = await _counts(db, sport.id, lg.id, since)
            print(f"{lg.slug:<14} {before[lg.slug][0]:>10} {before[lg.slug][1]:>10}")

    if not confirm:
        print(
            "\nDRY RUN -- nothing written. Re-run with --confirm to ingest, then run\n"
            "    PYTHONPATH=. python scripts/replay_elo.py --sport nba --confirm\n"
            "to put Elo back in chronological order across competitions."
        )
        return 0

    for lg in leagues:
        try:
            await _ingest_fixtures_for_league(sport, lg, days_back=days_back)
            print(f"ingested {lg.slug}")
        except Exception as exc:  # one league's provider error must not strand the rest
            print(f"FAILED {lg.slug}: {type(exc).__name__}: {exc}")

    async with async_session_factory() as db:
        print(f"\n{'league':<14} {'completed':>10} {'postponed':>10}   (after)")
        for lg in leagues:
            now_counts = await _counts(db, sport.id, lg.id, since)
            print(
                f"{lg.slug:<14} {now_counts[0]:>10} {now_counts[1]:>10}"
                f"   (was {before[lg.slug][0]}/{before[lg.slug][1]})"
            )
    print(
        "\nNOW RUN:  PYTHONPATH=. python scripts/replay_elo.py --sport nba --confirm\n"
        "Elo was applied league by league above and is misordered for clubs that play in\n"
        "both a domestic league and the EuroLeague."
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days-back", type=int, default=DEFAULT_DAYS_BACK)
    parser.add_argument("--confirm", action="store_true", help="write (default is a dry run)")
    args = parser.parse_args()
    return asyncio.run(run(args.days_back, args.confirm))


if __name__ == "__main__":
    raise SystemExit(main())
