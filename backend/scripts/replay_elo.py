"""Recompute every team's persistent Elo rating for one sport by replaying its settled matches
in CHRONOLOGICAL ORDER.

WHY THIS HAS TO EXIST: Elo is path-dependent. Team.elo_rating is maintained incrementally, one
update per settled match, inside ingest_fixtures._maybe_settle_outcome -- and that settles in
whatever order the ingest happens to visit fixtures, which is PER LEAGUE. On a normal daily run
the misordering spans hours and is immaterial. Over a recovery run it is not: when
API-Basketball's subscription lapsed, seven European leagues went dark for five weeks, and
replaying them league by league would apply a club's December EuroLeague games before its
November domestic ones.

THAT IS NOT HYPOTHETICAL FOR BASKETBALL, which is why this was written for it. API-Basketball
uses ONE global team namespace, so a club carries a single Team row across every competition it
enters -- measured: 4 clubs play in both the ACB and the EuroLeague, 2 in both Lega A and the
EuroLeague. Their rating is the accumulated result of BOTH competitions interleaved by date.

DETERMINISTIC AND IDEMPOTENT. It resets every team to INITIAL_ELO and walks all of that sport's
Outcomes ordered by kickoff, using the same apply_match_result as live settlement and training.
Running it twice gives the same answer; running it after a correctly-ordered ingest changes
nothing, which is what makes the dry run a useful check in its own right.

READ THE DRY RUN BEFORE CONFIRMING. It reports how many teams move and by how much. A healthy
result after a basketball recovery is that dual-competition clubs move and nobody else does --
if teams in a single competition shift materially, the ordering assumption is wrong somewhere
and that is worth understanding before writing.

LIMIT: it replays the Outcomes WE HOLD. It cannot invent history from before this database
existed, so it reproduces the incremental walk rather than improving on it -- ordering is the
only thing it fixes. A sport whose outcome rows have been deleted (tennis lost 12 impossible
draws) would be rebuilt from the surviving set, which is the honest state but not the old value.

    PYTHONPATH=. python scripts/replay_elo.py --sport nba
    PYTHONPATH=. python scripts/replay_elo.py --sport nba --confirm
"""

import argparse
import asyncio
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(BACKEND_DIR / ".env")

from sqlalchemy import select  # noqa: E402

from app.core.database import async_session_factory  # noqa: E402
from app.fixtures.models import Fixture, Team  # noqa: E402
from app.history.models import Outcome  # noqa: E402
from app.models_ml.elo import INITIAL_ELO, apply_match_result  # noqa: E402
from app.sports.models import Sport  # noqa: E402

# A move smaller than this is rounding, not a reordering, and listing it only buries the real
# ones. K_FACTOR is 32, so a single match moves a rating by up to 16 points.
MATERIAL_MOVE = 0.5


async def replay(sport_slug: str, confirm: bool) -> int:
    async with async_session_factory() as db:
        sport = (
            await db.execute(select(Sport).where(Sport.slug == sport_slug))
        ).scalar_one_or_none()
        if sport is None:
            print(f"no sport with slug {sport_slug!r}")
            return 1

        teams = (await db.execute(select(Team).where(Team.sport_id == sport.id))).scalars().all()
        by_id = {t.id: t for t in teams}
        before = {t.id: t.elo_rating for t in teams}

        # ORDERED BY KICKOFF, NOT settled_at: settled_at records when WE observed the result,
        # which during a recovery run is "all at once, in league order" -- precisely the
        # ordering this script exists to undo.
        rows = (
            await db.execute(
                select(Outcome, Fixture)
                .join(Fixture, Fixture.id == Outcome.fixture_id)
                .where(Fixture.sport_id == sport.id)
                .order_by(Fixture.kickoff_utc.asc(), Fixture.id.asc())
            )
        ).all()

        ratings: dict = {t.id: INITIAL_ELO for t in teams}
        applied = skipped = 0
        for outcome, fixture in rows:
            home, away = fixture.home_team_id, fixture.away_team_id
            if home not in ratings or away not in ratings:
                # A settled fixture whose team row has gone. Counted rather than ignored.
                skipped += 1
                continue
            ratings[home], ratings[away] = apply_match_result(
                ratings[home], ratings[away], outcome.home_score, outcome.away_score
            )
            applied += 1

        moved = []
        for team_id, new in ratings.items():
            old = before.get(team_id)
            if old is None or abs(old - new) >= MATERIAL_MOVE:
                moved.append((by_id[team_id].name, old, new))
        moved.sort(key=lambda r: -abs((r[1] or INITIAL_ELO) - r[2]))

        print(
            f"sport={sport_slug}  teams={len(teams)}  "
            f"outcomes replayed={applied}  skipped={skipped}"
        )
        print(f"ratings that would change by >= {MATERIAL_MOVE}: {len(moved)}")
        for name, old, new in moved[:25]:
            shown = "none" if old is None else f"{old:7.1f}"
            print(f"   {name[:34]:<34} {shown} -> {new:7.1f}")
        if len(moved) > 25:
            print(f"   ... and {len(moved) - 25} more")

        if not confirm:
            print("\nDRY RUN -- nothing written. Re-run with --confirm to apply.")
            return 0

        for team_id, new in ratings.items():
            by_id[team_id].elo_rating = new
        await db.commit()
        print(f"\nwrote {len(ratings)} ratings")
        return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sport", required=True, help="sport slug, e.g. nba / football / tennis")
    parser.add_argument("--confirm", action="store_true", help="write (default is a dry run)")
    args = parser.parse_args()
    return asyncio.run(replay(args.sport, args.confirm))


if __name__ == "__main__":
    raise SystemExit(main())
