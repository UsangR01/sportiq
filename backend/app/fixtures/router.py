import asyncio
import dataclasses
import json
import logging
import time
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.database import async_session_factory, get_db
from app.fixtures.corners_availability import (
    corner_selection_is_publishable,
    offers_corners,
)
from app.fixtures.goals_availability import offers_goals
from app.fixtures.league_availability import (
    SUPPRESSED_LEAGUES,
    SUPPRESSED_LEAGUES_INCLUDING_HISTORY,
    suppressed_markets_for,
)
from app.fixtures.match_stats_cache import get_cached_match_stats, set_cached_match_stats
from app.fixtures.models import Fixture, FixtureLiveState, FixtureStatus, Team, TeamFeatures
from app.fixtures.schemas import (
    BestPick,
    ComparisonStat,
    DriverRow,
    ExtraMarketsResponse,
    FixtureDetail,
    FixtureSummary,
    HeadToHeadResponse,
    LiveStateResponse,
    MarketCountsResponse,
    MeetingRow,
    OddsLineResponse,
    PredictionResponse,
    StandingRowResponse,
    StandingsResponse,
    TeamFeaturesResponse,
    TeamFixtureRow,
    TeamScheduleResponse,
    TotalsProbability,
)
from app.models_ml.corners_reference import blend_probability, bulk_corners_reference
from app.models_ml.markets import (
    CORNERS_DISPERSION,
    CORNERS_LINES,
    GOALS_LINES,
    double_chance_probs,
    over_under_probs,
)
from app.odds.models import Odds
from app.odds.service import current_odds_by_fixture_market
from app.picks.service import (
    best_available_odds,
    best_totals_odds,
    latest_price_per_bookmaker,
)
from app.predictions.explanation import explain_pick
from app.predictions.live_risk import PickState
from app.predictions.live_risk import evaluate as evaluate_live_risk
from app.predictions.models import Prediction, PredictionKind
from app.sports.models import League, Sport

logger = logging.getLogger(__name__)

router = APIRouter(tags=["fixtures"])

_VALID_LINES_BY_MARKET = {"goals_total": GOALS_LINES, "corners_total": CORNERS_LINES}


@dataclass(frozen=True)
class _MarketCandidate:
    selection: str
    probability: float | None
    odds: float | None
    market: str
    line: float | None
    # Carried through from the Prediction row so the client can tell a well-informed
    # probability from one the model effectively fell back to the base rate for.
    feature_completeness: float | None = None
    # When the underlying prediction was generated, and the last materially different
    # probability this pick superseded — see BestPick's own docstring for why a recomputed,
    # unstored pick needs to say so on the card.
    as_of: datetime | None = None
    previous_probability: float | None = None
    # The raw stored TreeSHAP blob from the Prediction row, resolved into display rows per
    # candidate in _candidate_to_best_pick -- because the SIGN depends on which selection is
    # being shown, so it cannot be resolved once for the fixture.
    driver_contributions: dict | None = None


def _build_extra_markets(
    prediction: Prediction, reference_corners: float | None = None
) -> ExtraMarketsResponse:
    """Derives double chance and Over/Under goals/corners probabilities from an existing
    Prediction row — see app/models_ml/markets.py for why none of this needs a new model or
    a live recompute (double chance is arithmetic on home/draw/away; totals reuse the stored
    xg_home/xg_away and corners_xg_home/corners_xg_away as a Poisson rate).

    Corners take the same historical blend the feed's picks do, so the detail screen cannot
    quote a different number from the card that led the user to it."""
    home_or_draw, away_or_draw = double_chance_probs(
        prediction.home_prob, prediction.draw_prob, prediction.away_prob
    )
    goals_total = (
        prediction.xg_home + prediction.xg_away
        if prediction.xg_home is not None and prediction.xg_away is not None
        else None
    )
    corners_total = (
        prediction.corners_xg_home + prediction.corners_xg_away
        if prediction.corners_xg_home is not None and prediction.corners_xg_away is not None
        else None
    )
    goals_probs = over_under_probs(goals_total, GOALS_LINES)
    reference_probs = over_under_probs(reference_corners, CORNERS_LINES, CORNERS_DISPERSION)
    corners_probs = {
        line: (
            blend_probability(under, reference_probs.get(line, (None, None))[0]),
            blend_probability(over, reference_probs.get(line, (None, None))[1]),
        )
        for line, (under, over) in over_under_probs(
            corners_total, CORNERS_LINES, CORNERS_DISPERSION
        ).items()
    }
    return ExtraMarketsResponse(
        double_chance_home_or_draw_prob=home_or_draw,
        double_chance_away_or_draw_prob=away_or_draw,
        goals_totals=[
            TotalsProbability(line=line, under_prob=under, over_prob=over)
            for line, (under, over) in goals_probs.items()
        ],
        corners_totals=[
            TotalsProbability(line=line, under_prob=under, over_prob=over)
            for line, (under, over) in corners_probs.items()
        ],
    )


def _newest_odds_per_book(rows: list) -> list:
    """One current row per bookmaker/market/line, for the ORM objects the odds endpoints return.

    Same reason as latest_price_per_bookmaker, which does this for the dict form used by pick
    selection: Odds rows are append-only snapshots, so a fixture accumulates 8.7 per bookmaker
    on average and up to 47. Returning them all makes the odds list a price history rendered as
    if every line were separately available.

    Keyed case-insensitively, because TheRundown writes "draftkings" and API-Football
    "Draftkings" for the same book."""
    newest: dict[tuple, object] = {}
    for row in rows:
        key = ((row.bookmaker or "").strip().lower(), row.market, row.line)
        seen = newest.get(key)
        if seen is None or (
            row.updated_at is not None
            and (seen.updated_at is None or row.updated_at > seen.updated_at)
        ):
            newest[key] = row
    return list(newest.values())


def _fixture_query():
    home_team = aliased(Team)
    away_team = aliased(Team)
    return (
        select(
            Fixture,
            Sport.slug,
            League.slug,
            League.name,
            League.country,
            home_team.name,
            away_team.name,
        )
        .join(Sport, Sport.id == Fixture.sport_id)
        .join(League, League.id == Fixture.league_id)
        .join(home_team, home_team.id == Fixture.home_team_id)
        .join(away_team, away_team.id == Fixture.away_team_id)
    )


def _to_summary(
    fixture: Fixture,
    sport_slug: str,
    league_slug: str,
    league_name: str,
    league_country: str | None,
    home_name: str,
    away_name: str,
    best_pick: BestPick | None = None,
    all_market_picks: list[BestPick] | None = None,
    live_state: LiveStateResponse | None = None,
) -> FixtureSummary:
    return FixtureSummary(
        id=fixture.id,
        sport_slug=sport_slug,
        league_slug=league_slug,
        league_name=league_name,
        league_country=league_country,
        home_team=home_name,
        away_team=away_name,
        kickoff_utc=fixture.kickoff_utc,
        status=fixture.status.value,
        season=fixture.season,
        tournament_name=fixture.tournament_name,
        tournament_surface=fixture.tournament_surface,
        tournament_location=fixture.tournament_location,
        kickoff_is_estimated=fixture.kickoff_is_estimated,
        best_pick=best_pick,
        all_market_picks=all_market_picks or [],
        live_state=live_state,
    )


def _stamp_live_status(rows, best_picks: dict, live_states: dict) -> None:
    """Attach the in-play state of each pick, for fixtures that are actually in play.

    Only LIVE fixtures. A scheduled one has nothing to be on track for, and a completed one is
    settled — the card already shows a tick or a cross there, and a stale "AT RISK" beside a
    final score would contradict it.

    See app/predictions/live_risk.py for what can and cannot be judged; anything it cannot
    answer stays None and renders no tag at all.
    """
    for row in rows:
        fixture, sport_slug = row[0], row[1]
        if fixture.status != FixtureStatus.LIVE:
            continue
        pick = best_picks.get(fixture.id)
        state = live_states.get(fixture.id)
        if pick is None or state is None:
            continue
        evaluated = evaluate_live_risk(
            sport_slug=sport_slug,
            market=pick.market,
            selection=pick.selection,
            line=pick.line,
            home_score=state.home_score,
            away_score=state.away_score,
            match_minute=state.match_minute,
        )
        if evaluated is not PickState.UNKNOWN:
            pick.live_status = evaluated.value


async def _bulk_live_states(db: AsyncSession, fixture_ids: list) -> dict:
    """Bulk-fetch FixtureLiveState for a whole page of /fixtures results — same one-query-not-
    N pattern as _bulk_best_picks, so the Home feed can show a score inline without a
    per-fixture round trip."""
    if not fixture_ids:
        return {}
    rows = (
        (
            await db.execute(
                select(FixtureLiveState).where(FixtureLiveState.fixture_id.in_(fixture_ids))
            )
        )
        .scalars()
        .all()
    )
    return {
        row.fixture_id: LiveStateResponse.model_validate(row, from_attributes=True) for row in rows
    }


def _all_market_candidates(
    prediction: Prediction,
    odds_by_market: dict[str, list[dict]],
    reference_corners: float | None = None,
) -> list[_MarketCandidate]:
    """Every real candidate outcome across all four markets for one fixture's prediction —
    h2h (home/draw/away), double chance (1X/X2), Over/Under goals (per GOALS_LINES), Over/Under
    corners (per CORNERS_LINES). Candidates whose probability isn't computable (e.g. no
    draw_prob for NBA, no xg_home/away yet on an older prediction) are simply omitted, never
    fabricated. Odds are looked up per-market from odds_by_market (grouped by DB Odds.market,
    see _bulk_best_picks) — a candidate can have a real probability but no odds yet."""
    candidates: list[_MarketCandidate] = []

    h2h_odds = best_available_odds(odds_by_market.get("h2h", []))
    candidates.append(_MarketCandidate("home", prediction.home_prob, h2h_odds["home"], "h2h", None))
    if prediction.draw_prob is not None:
        candidates.append(
            _MarketCandidate("draw", prediction.draw_prob, h2h_odds["draw"], "h2h", None)
        )
    candidates.append(_MarketCandidate("away", prediction.away_prob, h2h_odds["away"], "h2h", None))

    dc_odds = best_available_odds(odds_by_market.get("double_chance", []))
    home_or_draw, away_or_draw = double_chance_probs(
        prediction.home_prob, prediction.draw_prob, prediction.away_prob
    )
    if home_or_draw is not None:
        candidates.append(
            _MarketCandidate("1X", home_or_draw, dc_odds["home"], "double_chance", None)
        )
    if away_or_draw is not None:
        candidates.append(
            _MarketCandidate("X2", away_or_draw, dc_odds["away"], "double_chance", None)
        )

    goals_total = (
        prediction.xg_home + prediction.xg_away
        if prediction.xg_home is not None and prediction.xg_away is not None
        else None
    )
    for line, (under, over) in over_under_probs(goals_total, GOALS_LINES).items():
        over_odds, under_odds = best_totals_odds(odds_by_market.get("total", []), line)
        if over is not None:
            candidates.append(_MarketCandidate("over", over, over_odds, "goals_total", line))
        if under is not None:
            candidates.append(_MarketCandidate("under", under, under_odds, "goals_total", line))

    corners_total = (
        prediction.corners_xg_home + prediction.corners_xg_away
        if prediction.corners_xg_home is not None and prediction.corners_xg_away is not None
        else None
    )
    # The corners model alone measured WORSE than always backing the more common side (52.1%
    # vs 59.4% at the 10.5 line, on gated picks over 1,277 held-out fixtures), so its
    # probabilities are blended toward a rolling attack/defence reference before they can
    # become a pick. See app/models_ml/corners_reference.py for the measurement and for why
    # head-to-head, the intuitive choice, is deliberately not the reference.
    reference_probs = over_under_probs(reference_corners, CORNERS_LINES, CORNERS_DISPERSION)
    for line, (under, over) in over_under_probs(
        corners_total, CORNERS_LINES, CORNERS_DISPERSION
    ).items():
        ref_under, ref_over = reference_probs.get(line, (None, None))
        under = blend_probability(under, ref_under)
        over = blend_probability(over, ref_over)
        over_odds, under_odds = best_totals_odds(odds_by_market.get("corners_total", []), line)
        if over is not None:
            candidates.append(_MarketCandidate("over", over, over_odds, "corners_total", line))
        if under is not None:
            candidates.append(_MarketCandidate("under", under, under_odds, "corners_total", line))

    # Stamped once here rather than threaded through every construction above: completeness is
    # a property of the PREDICTION, identical for every candidate derived from it.
    return [
        replace(
            candidate,
            feature_completeness=prediction.feature_completeness,
            driver_contributions=prediction.driver_contributions,
        )
        for candidate in candidates
    ]


def _candidate_to_best_pick(candidate: _MarketCandidate, *, with_drivers: bool = False) -> BestPick:
    """`with_drivers` OFF BY DEFAULT, because only the headline pick is ever explained.

    A fixture yields up to 17 candidates and all_market_picks returns every one of them.
    Explaining each meant running the grouping over ~24 contributions 17 times per fixture and
    serialising three driver rows for each -- roughly 850 explanations and 2,550 rows on a
    single day's feed, none of which any client reads: the mobile app renders drivers from
    best_pick alone, and the per-market chip breakdown that once consumed all_market_picks was
    removed. Measured at 443KB for one day's response before this.
    """
    # Resolved per candidate rather than per fixture: "positive supports the pick" means the
    # contributions flip sign between a home pick and an away one on the same prediction.
    explanation = (
        explain_pick(
            candidate.driver_contributions, market=candidate.market, selection=candidate.selection
        )
        if with_drivers
        else None
    )
    return BestPick(
        selection=candidate.selection,
        probability=candidate.probability,
        odds=candidate.odds,
        market=candidate.market,
        line=candidate.line,
        feature_completeness=candidate.feature_completeness,
        as_of=candidate.as_of,
        previous_probability=candidate.previous_probability,
        drivers=(
            [
                DriverRow(label=row.label, contribution=row.contribution, weight=row.weight)
                for row in explanation.rows
            ]
            if explanation is not None
            else None
        ),
        drivers_are_market_blind=explanation is not None and explanation.is_market_blind,
    )


# How far the model's probability may exceed the bookmaker's implied probability before the
# pick is treated as model error rather than edge. Real betting edges are small (low single
# digits); a double-digit disagreement with a liquid market is overwhelmingly more likely to be
# a miscalibrated model than free money. Chosen against real measured data, not intuition: the
# feed was surfacing Over/Under picks claiming ~85% at odds of 1.60 (≈60% implied after vig) —
# a ~25-point disagreement — and those picks were measured delivering only ~70%. 0.15 is
# deliberately loose enough to keep genuine value while removing the egregious cases.
# How far a probability must move before the card is worth telling the user it moved. Two
# tenths of a point is noise from a feature refresh; five points is a different recommendation
# in all but name. Set at 0.02 so the "was X%" line stays rare enough to mean something --
# a badge that appears on every card is wallpaper.
MIN_REPORTABLE_PROBABILITY_MOVE = 0.02

MAX_EDGE_OVER_MARKET = 0.40
# That bound was calibrated against MEASURED Over/Under overconfidence, and applying it
# unchanged to the 3-way markets proved too strict. A totals market has two outcomes and a
# tight price, so a double-digit disagreement there really is a red flag. A 1X2 market has
# three, and a genuine underdog call legitimately diverges far from the price: in a real case
# (Shenyang Urban 3-1 Shanghai Shenhua) the model said home 57% against a 3.90 price implying
# 25.6% — a 31-point gap — and was RIGHT. Under one shared bound that fixture surfaced no pick
# at all, because every 1X2 and double-chance candidate was rejected while the only survivor
# sat below its own base rate.
#
# So the strict bound stays where it was earned, and a looser one applies where three-way
# uncertainty makes a large disagreement ordinary rather than suspicious.
# Loosened to a sanity backstop rather than an active filter. The tight 0.15 bound was
# introduced to suppress overconfident Over/Under picks, but the base-rate gate
# (MARKET_BASE_RATES) does that job better and more precisely: it removes picks that say
# NOTHING, instead of penalising picks merely for being confident. Keeping both meant the
# guard rejected genuinely winning picks - in a real case (Qingdao 2-0, i.e. under 3.5) the
# 85% under-3.5 call was thrown out for beating the price by 20 points, and it would have won.
#
# What survives here is only the truly absurd: a claim so far from the market that it almost
# certainly reflects stale odds or a broken feature vector rather than a view.
MAX_EDGE_BY_MARKET: dict[str, float] = {}


def _max_edge_for(market: str) -> float:
    return MAX_EDGE_BY_MARKET.get(market, MAX_EDGE_OVER_MARKET)


# What each market returns "for free", measured across all 8,718 real pooled fixtures
# (EPL/Brasileirao/MLS/CSL/Scottish Premiership). These are empirical, not assumed.
#
# They exist because an ABSOLUTE probability floor structurally selects for the LEAST
# informative market. Over/Under probabilities sit naturally near their base rate - "under 3.5
# at 68%" clears a 60% floor arithmetically while carrying no information at all, since 69.4%
# of real fixtures finish under 3.5 anyway. Meanwhile a genuine 57% home call, which is 11
# points above football's real home-win rate, fails the same floor. Measured across every
# prediction, no h2h probability ever reached 0.60 at all.
#
# The real case that exposed this: Shenyang Urban 3-1 Shanghai Shenhua. The model called home
# at 57% and was RIGHT, but that pick failed the 60% floor, leaving only "under 3.5 at 68%" -
# which is below its own base rate, and lost.
MARKET_BASE_RATES: dict[tuple[str, str, float | None], float] = {
    ("h2h", "home", None): 0.4582,
    ("h2h", "draw", None): 0.2538,
    ("h2h", "away", None): 0.2879,
    ("double_chance", "1X", None): 0.7121,
    ("double_chance", "X2", None): 0.5418,
    ("goals_total", "under", 1.5): 0.2338,
    ("goals_total", "over", 1.5): 0.7662,
    ("goals_total", "under", 2.5): 0.4641,
    ("goals_total", "over", 2.5): 0.5359,
    ("goals_total", "under", 3.5): 0.6941,
    ("goals_total", "over", 3.5): 0.3059,
    ("goals_total", "under", 4.5): 0.8481,
    ("goals_total", "over", 4.5): 0.1519,
    ("corners_total", "under", 9.5): 0.4545,
    ("corners_total", "over", 9.5): 0.5455,
    ("corners_total", "under", 10.5): 0.5703,
    ("corners_total", "over", 10.5): 0.4297,
}

# Base rates are PER SPORT. The table above is football's, measured on football fixtures, and
# applying it to another sport silently changes what "informative" means.
#
# Tennis is the case that forced this. "Home" there is not a venue — tennis has no home court —
# it is an arbitrary but stable tiebreak (lower external player id, see
# balldontlie_tennis.py:_home_away_players). That tiebreak is not 50/50: measured over 17,434
# real completed ATP matches (2021-2025), the lower-id player wins 62.17%, and 61.77% across
# all 64,245 matches back to 2007. Ids correlate loosely with how long a player has been on
# tour, so the lower id is usually the more established player.
#
# Judged against football's 45.82%, a tennis "home 55%" call looked like +9 points of real
# information when it is actually 7 points BELOW what the tiebreak alone gives you. The gate
# was admitting picks that say less than nothing.
#
# Measured with ml/data/tennis_match_stats_atp.parquet; cross-checked against the independent
# training game log, which agrees to four decimals (0.6217). A first attempt disagreed
# (0.5198) purely because PLAYER_ID is stored as a string, so min() compared "10" < "9"
# lexicographically — worth knowing before re-deriving these.
_TENNIS_BASE_RATES: dict[tuple[str, str, float | None], float] = {
    # DELIBERATELY EMPTY. Tennis abstains from the base-rate gate entirely, for the same reason
    # it already abstained for draw/double-chance/goals/corners: those keys are absent rather
    # than zeroed, so _base_rate returns None and the gate declines to judge a market this sport
    # does not have. HOME/AWAY IS SUCH A MARKET.
    #
    # It used to hold ("h2h","home"): 0.6217 and ("h2h","away"): 0.3783. Those numbers were real
    # — the player labelled "home" does win about that often — but "home" in tennis is not a
    # venue. app/adapters/balldontlie_tennis.py:_home_away_players assigns home = the LOWER
    # BallDontLie player id, purely so a fixture's sides cannot flip between an early scheduled
    # ingest and a later completed one. Measured 2026-08-13, that ordering is a weak proxy for
    # strength: corr(player_id, rank_points) = -0.11, and the lower-id player is the
    # higher-ranked one 69% of the time. So the base rate encoded "the stronger player usually
    # wins" wearing a home/away label.
    #
    # Two things followed, and the second is why this is now empty rather than merely refreshed:
    #   1. DOUBLE COUNTING. rank_diff is the model's primary feature, so its probability for the
    #      home player ALREADY prices in that he is the stronger one. Requiring him to clear a
    #      prior that exists BECAUSE he is the stronger one charges the same fact twice.
    #   2. THE BARS CANNOT BE SYMMETRIC. Two base rates summing to 1, each plus 5pp, put the bar
    #      at 0.672 for home and 0.428 for away — symmetric around the base-rate split, not
    #      around 0.5. Against a model whose probabilities cluster in 0.44-0.69 the away slot
    #      almost always clears and the home slot almost never does. Measured over all 669
    #      tennis predictions: 167 (25.0%) were INVERTED — the model favoured home, home failed
    #      its bar, away cleared it, so the product recommended the player the model rated LOWER.
    #
    # The gate is also redundant here. "Is this confident enough to show?" is already answered by
    # the user's own min_probability slider (default 0.6), by MIN_FEATURE_COMPLETENESS, and by
    # MAX_EDGE_OVER_MARKET — all in coordinates a user can see. This was a fourth, hidden filter
    # keyed on our own row ordering.
    #
    # WHAT WOULD BRING A GATE BACK, pre-registered before the data exists: a tennis pick should
    # have to beat the strategy a user could actually run — "back the higher-ranked player",
    # which hits 0.6296 over 17,480 real matches (Hard 0.6325 / Clay 0.6202 / Grass 0.6377, a
    # 1.75pp spread, so it is not surface-dependent in any way that matters). train_tennis.py
    # now reports the model against exactly that, pooled and per surface. Reintroduce a gate
    # only if the model beats that baseline by >= 3pp on the test split AND the per-surface
    # figures do not show the edge coming from one surface alone. The current margin is 1.6pp
    # (63.86% vs 62.22%), which is why the honest response today is no gate rather than a gate
    # against an artifact.
}

# Basketball's own measured rates, replacing football's. The borrowed numbers were not merely
# imprecise, they were the WRONG SHAPE: football's h2h is a THREE-WAY market whose home share is
# 0.4582 because a quarter of its outcomes are draws. Basketball has no draw, so home and away
# must sum to 1, and borrowing a three-way split put both bars far below the no-skill line:
#
#     borrowed   home 0.4582 -> bar 0.5082     away 0.2879 -> bar 0.3379
#     measured   home 0.5506 -> bar 0.6006     away 0.4494 -> bar 0.4994
#
# A home pick at 0.52 therefore PASSED while sitting below the 0.5506 rate that backing every
# home team gets for free -- the gate admitting picks that say less than nothing, which is
# exactly the fault _TENNIS_BASE_RATES above was emptied for. Unlike tennis this is corrected
# rather than abandoned, because basketball's "home" IS a venue: home-court advantage is a real
# causal effect and "back the home team" is a strategy someone could actually run, so the same
# reasoning that keeps football's rates applies here.
#
# MEASURED, both from real completed games rather than assumed:
#     NBA    n=7,220  0.5518   (ml/data/nba_game_log*.parquet, six seasons via nba_api)
#     WNBA   n=  777  0.5393   (ml/data/basketball_game_log_wnba.parquet, 2022-2024)
#     pooled n=7,997  0.5506
#
# ONE RATE FOR BOTH LEAGUES, and that is defensible here only because they agree: 1.25pp apart,
# and BASE_RATES_BY_SPORT has no league dimension. It would NOT be defensible for the European
# leagues, which run 0.571 (Turkey) to 0.649 (Italy) -- so if those are ever served, this needs
# a per-league lookup rather than a second borrowed constant. See CLAUDE.md's basketball entry.
#
# MEASURED COST: ZERO PUBLISHED CARDS ALTERED, and zero upcoming picks lost.
#
# Verified in production after the change rather than predicted: every basketball pick still
# sitting below the new bar (31 of them, minimum 0.5231) is PAST KICKOFF, so pick_freeze.py
# serves it from the frozen candidate list and short-circuits before any guard runs. Every
# fixture with a FUTURE kickoff clears the new bar already -- the lowest is 0.6421.
#
# An earlier version of this comment said the correction would remove 34 picks, 29 of them
# settled, for a user who lowered their slider. THAT WAS WRONG, and the error is worth keeping
# visible because it was the pessimistic direction: it ignored the kickoff freeze, which exists
# precisely so a guard tightened after the fact cannot reach backwards. The MIN_FEATURE_
# COMPLETENESS 0.25 -> 0.35 episode that deleted 21 published picks happened BEFORE that freeze
# existed; this correction cannot repeat it.
#
# Only h2h is listed. Basketball has no draw, so double_chance cannot exist for it, and
# goals_total/corners_total are football markets -- those keys stay ABSENT rather than zeroed,
# so _base_rate returns None and the gate declines to judge a market the sport does not have.
_BASKETBALL_BASE_RATES: dict[tuple[str, str, float | None], float] = {
    ("h2h", "home", None): 0.5506,
    ("h2h", "away", None): 0.4494,
}

BASE_RATES_BY_SPORT: dict[str, dict[tuple[str, str, float | None], float]] = {
    "tennis": _TENNIS_BASE_RATES,
    # Covers the WNBA too: both leagues share Sport(slug="nba"), which is why one rate had to
    # be checked against both rather than taken from the NBA alone.
    "nba": _BASKETBALL_BASE_RATES,
}

# How far above its market's base rate a pick must sit to count as saying anything. A pick at
# or below base rate is not a prediction, it is the league average wearing a percentage sign.
MIN_EDGE_OVER_BASE_RATE = 0.05

# How much of the model's own feature vector must have had a real value for its output to be
# offered as a pick. Below this the number is not a prediction about the fixture; it is the
# model's fallback prior with a team name attached.
#
# The motivating case: Tottenham vs Newcastle, 2026-08-29, with 3 of 31 features populated
# (EPL's season had not started, so neither side had played a match). It served 1X at 99.7% --
# Newcastle to neither win nor draw at 0.3%. Running the same near-empty vector through the
# previous 9-league artefact gave 93.6%, so this predates the 18-league pool and pooling made
# an existing defect worse rather than creating it.
#
# MEASURED, not chosen by feel, over all 159 football predictions carrying a completeness
# value (fraction of picks whose best 1X/X2 probability was extreme):
#
#     completeness    n    >=0.90    settled accuracy
#     0.00-0.15      26    22 (85%)   0% (n=1)
#     0.15-0.25       8     1 (13%)  43% (n=7)
#     0.25-0.35      17     1  (6%)  33% (n=3)
#     0.35-0.50      44     0  (0%)  38% (n=13)
#     0.50+          64    62 (97%)  81% (n=64)
#
# The 0.50+ row is why this is a completeness floor and NOT a cap on extreme probabilities:
# that band is just as extreme and is 81% correct on a real settled sample. Confident output
# built on real data is the product working. Capping by probability would blunt exactly the
# band that earns its confidence while leaving the empty-vector band untouched.
#
# 0.25 was where the EXTREMENESS cliff is -- 85% extreme below it, 6% just above -- and that
# reading still stands. It was set deliberately BELOW mobile's LOW_CONFIDENCE_COMPLETENESS of
# 0.35 on the reasoning that the two are different instruments: 0.35 dims a badge, a soft signal
# that costs nothing if over-applied, while this removes a pick outright.
#
# RAISED TO 0.35 on 2026-08-13, and NOT on the strength of the accuracy numbers. Stating that
# plainly because the accuracy numbers were the stated reason before they were looked at
# properly, and they do not support it -- every band interval overlaps every other:
#
#     football, settled, one row per fixture
#     0.00-0.25   n= 9   acc 0.333   95% CI [0.12, 0.65]
#     0.25-0.35   n= 5   acc 0.200   95% CI [0.04, 0.62]
#     0.35-0.50   n=13   acc 0.385   95% CI [0.18, 0.64]
#     0.50-0.65   n= 6   acc 0.833   95% CI [0.44, 0.97]
#
# The 0.200 rests on FIVE fixtures; two more correct results would make it 0.60. If anything
# these hint at a cliff nearer 0.50, on n=6, which is thinner still. No floor can be located
# from this, and the earlier claim that two measurements "agree on 0.35" was wrong.
#
# The two reasons that DO hold, neither of them statistical:
#   1. COHERENCE. Mobile dims below 0.35 and captions it "limited data". Between 0.25 and 0.35
#      the product therefore recommended a pick while simultaneously telling the user its data
#      was limited. That is incoherent whatever the accuracy turns out to be, and one of the two
#      numbers had to move; the safer direction is the one that shows fewer, better-founded
#      picks.
#   2. IT COSTS NOTHING TODAY. Measured at the time of the change: ZERO upcoming picks sit in
#      the 0.25-0.35 band (football 143 upcoming, mean completeness 0.540; tennis 4, mean
#      0.839). It is protection for the next season opening, when EPL and the Scottish
#      Premiership last ran at 0.12-0.19, not a cut to the current feed.
#
# NOT raised to 0.50, though the same weak evidence points there: that would drop 11 real
# upcoming football picks on the strength of a six-fixture band. Removing real picks needs
# better evidence than keeping them.
#
# Checked PER SPORT rather than assumed, because applying a football-derived constant to tennis
# is exactly the error that made the tennis base-rate gate invert a quarter of its picks (see
# _TENNIS_BASE_RATES). Tennis has 3 settled fixtures in the affected band and 0 upcoming, so it
# is neither helped nor harmed.
#
# WHEN TO REVISIT: football currently has 33 settled fixtures carrying a completeness value.
# At 93 -- the MIN_REPORTABLE_N used by /history, the smallest n whose Wilson interval is under
# 20pp wide -- the bands become separable and this should be re-derived rather than re-argued.
#
# NULL passes deliberately. feature_completeness was added without a backfill because older
# predictions genuinely have no measurement -- treating unmeasured as failing would silently
# erase every prediction made before that migration.
MIN_FEATURE_COMPLETENESS = 0.35

# The floor a SETTLED fixture is judged against. This is the value MIN_FEATURE_COMPLETENESS held
# before it was raised on 2026-08-13, and that is exactly why it exists.
#
# The settled exemption was introduced because RAISING the floor reached backwards and deleted
# published results -- the Hearts v Dundee Utd card at 0.32, a corners pick that had been shown
# and had won. But it was implemented as "settled fixtures skip the floor entirely", which
# overshot: it also surfaced picks that never cleared the OLD floor either, and so were
# suppressed the whole time they were live and were never shown to anybody.
#
# Measured in production 2026-08-16, five such cards, the worst of them:
#
#     Chongqing Tongliang Long v SHANGHAI SIPG   away 1.00   completeness 0.23
#
# An away side at 100% off a vector that was 77% missing. ADDING a pick nobody saw is the same
# defect as deleting one they did -- the principle this module already states, applied against
# itself.
#
# So a settled fixture is judged against the floor that applied WHEN IT WAS LIVE, not against no
# floor at all. 0.25 restores everything the pre-raise product actually published while still
# refusing what it never did.
SETTLED_FEATURE_COMPLETENESS_FLOOR = 0.25

#: When MIN_FEATURE_COMPLETENESS was raised 0.25 -> 0.35.
#:
#: THIS DATE IS WHY THE SETTLED FLOOR EXISTS AT ALL, and applying that floor without it was a
#: real bug. A prediction made BEFORE this was judged against 0.25 and may genuinely have been
#: published at 0.32; one made AFTER was judged against 0.35 and was never shown to anybody.
#: Using the old floor for both meant a settled card could reveal a pick that had never appeared
#: while the match was playable -- reported as fixtures "coming on after the game was completed",
#: e.g. Hull City v Manchester United at completeness 0.265 on 2026-08-22.
#:
#: Measured when it was found: ELEVEN settled cards were showing a pick in the 0.25-0.35 band and
#: ALL ELEVEN had been predicted after this date, so none was the case the exemption protects.
#: Inventing a pick nobody saw is the same defect as deleting one they did -- the Hearts v Dundee
#: Utd complaint in the other direction -- and this is the second time that principle has had to
#: be applied to the same guard.
FEATURE_COMPLETENESS_FLOOR_RAISED_AT = datetime(2026, 8, 13, tzinfo=UTC)


def _completeness_floor_for(candidate: "_MarketCandidate", is_settled: bool) -> float:
    """The floor this pick was actually judged against when it could still be acted on.

    KNOWN LIMIT, stated rather than hidden: as_of is the prediction's created_at, which
    REGENERATION RESETS (91 football rows were reset on 2026-08-10 by a model change). A genuine
    old pick that has since been regenerated will therefore look new and stay hidden. That errs
    toward showing less rather than inventing more, which is the safer direction for a record.
    """
    if not is_settled:
        return MIN_FEATURE_COMPLETENESS
    if candidate.as_of is not None and candidate.as_of < FEATURE_COMPLETENESS_FLOOR_RAISED_AT:
        return SETTLED_FEATURE_COMPLETENESS_FLOOR
    return MIN_FEATURE_COMPLETENESS


def _base_rate(candidate: _MarketCandidate, sport_slug: str | None = None) -> float | None:
    """The share of real fixtures this outcome occurs in regardless of who is playing.

    Sport-specific rates win where they exist; otherwise the football-measured table applies.

    THIS DOCSTRING USED TO SAY NBA DELIBERATELY HAS NO OVERRIDE, on the grounds that its home
    rate sits "in the same 45-55% territory the football numbers describe". Measured 2026-10-04,
    that was true only at the very top edge -- basketball's real rate is 0.5506 against
    football's 0.4582 -- and it missed the structural point entirely: football's h2h is a
    three-way market and basketball's is two-way, so the two cannot share a split however close
    the numbers look. Basketball now has its own measured rates; see _BASKETBALL_BASE_RATES.

    None for a market/line with no measured base rate (a line we have not quantified, or a
    market the sport does not have). Such a candidate is not filtered out - we cannot judge its
    informativeness, and silently dropping it would be worse than admitting we do not know."""
    key = (candidate.market, candidate.selection, candidate.line)
    if sport_slug is not None:
        by_sport = BASE_RATES_BY_SPORT.get(sport_slug)
        if by_sport is not None:
            return by_sport.get(key)
    return MARKET_BASE_RATES.get(key)


def _edge_over_base_rate(
    candidate: _MarketCandidate, sport_slug: str | None = None
) -> float | None:
    """How much this pick beats its own market's base rate by - i.e. how much the model is
    actually telling us about THIS fixture, rather than about the sport in general."""
    base = _base_rate(candidate, sport_slug)
    if base is None or candidate.probability is None:
        return None
    return candidate.probability - base


def _implied_probability(odds: float) -> float:
    """The bookmaker's implied probability, before removing vig. Deliberately NOT vig-adjusted:
    doing so needs every outcome's price for that market, which isn't always ingested, and the
    un-adjusted figure is the CONSERVATIVE direction here — it overstates the book's implied
    probability slightly, so the measured edge comes out slightly smaller and the guard errs
    toward keeping a pick rather than dropping it."""
    return 1.0 / odds


def _expected_value(candidate: _MarketCandidate) -> float:
    """Profit per 1 unit staked at these odds: p*(odds-1) - (1-p), i.e. p*odds - 1."""
    return candidate.probability * candidate.odds - 1.0


# Markets barred from WINNING the headline pick, because they have been measured to carry no
# information about the specific fixture. This is not a confidence cap and not a base-rate
# guard — both of those judge an individual pick. This judges the MARKET, on whether its
# predicted value correlates with what actually happens.
#
# Measured on real settled fixtures, predicted total vs actual total:
#
#     goals_total     n=242   r=+0.049   0.2% of variance explained   <- barred
#     corners_total   n=234   r=+0.288   8.3% of variance explained   <- kept
#
# THE TWO SWAPPED PLACES, AND THIS SET SWAPPED WITH THEM ON 2026-08-30. Re-measured live over
# 24 days of settled fixtures, against market_signal.py's thresholds — fixed in advance, long
# before these numbers existed, precisely so this decision could not be argued afterwards:
#
#     goals_total     n=234   Spearman +0.197   CI [+0.071, +0.317]   ADMISSION PASSES
#     corners_total   n=232   Spearman -0.039   CI [-0.167, +0.090]   REVOCATION TRIGGERS
#
# Corners is now the market that cannot discriminate, and it is not a near miss: the interval
# straddles zero and its upper bound (+0.090) sits below the +0.15 that would admit it. What
# users saw while it led the card was worse than a coin flip — 54/122 = 0.443 over the same
# window — and BOTH SIDES of the 10.5 line were overconfident in the same direction (over
# claimed 0.561 and delivered 0.377; under claimed 0.714 and delivered 0.528), which
# calibration alone cannot produce and absence of signal explains exactly.
#
# Counterfactual on 8 days of real cards, graded with app/predictions/grading.py:
#
#     as shown (corners eligible)   103/167 = 0.617
#     with corners barred           109/167 = 0.653
#     cards left with no pick at all: 0
#
# Nothing is hidden either way: a barred market still appears in all_market_picks and in the
# fixture detail's Other Markets, and an explicit market=corners_total request is still
# honoured — asking for it is different from it winning by default.
NO_DEMONSTRATED_SIGNAL_MARKETS = frozenset({"corners_total"})


# The market FAMILIES the feed can be filtered to, in display order. Grouped rather than
# listed per selection because users think in one question ("show me match-result picks"),
# not in three -- and because splitting h2h into Home/Draw/Away would offer a Draw chip that
# can never return anything: MIN_EDGE_OVER_BASE_RATE requires a draw to reach 0.3038 while
# 92% of fixtures are given 0.2-0.3, and over the whole settled card history ZERO draw picks
# have ever reached a card.
MARKET_FAMILIES: tuple[str, ...] = ("h2h", "double_chance", "goals_total", "corners_total")

# The line a FAMILY chip stands for, for the two totals markets. The server owns these and
# returns them with the counts, because the client having its own copy is exactly how the
# first version drifted: the chip counted every goals line (49) while tapping it requested
# only 2.5 (43). A chip that overstates is worse than no chip.
#
# 2.5 goals and 9.5 corners are the standard, most-traded lines this project already models
# and prices against.
MARKET_CHIP_LINES: dict[str, float] = {"goals_total": 2.5, "corners_total": 9.5}


# Which of those families a SPORT can produce at all -- so a chip is never offered to a sport
# whose predictions structurally cannot fill it.
#
# THIS IS NOT ABOUT TODAY'S COUNT, and the two must not be conflated. A family with no picks
# today is still shown, dimmed, because chips that come and go between days make the row
# impossible to learn (see MarketChips in mobile). A family a sport can NEVER produce is a
# dead end whatever the day, and belongs off the row.
#
# Measured in production 2026-11-03 at the default 60% / 1.01, which is what makes this a fact
# rather than a guess:
#
#     football   h2h  19   double_chance 85   goals 25   corners 0
#     nba        h2h 128   double_chance  0   goals  0   corners 0
#     tennis     h2h 102   double_chance  0   goals  0   corners 0
#
# Those nine zeros are structural, not a quiet day: _all_market_candidates derives every
# non-h2h family from prediction columns -- draw_prob for double chance, xg_home/away for
# goals, corners_xg_* for corners -- and all three are NULL for basketball and tennis. Football
# corners at 0 is the OTHER case: a real market having a quiet day, which is why it stays.
#
# ON THE SERVER rather than in the client, for the reason MARKET_CHIP_LINES is: the client's
# own copy is exactly how the first version of these chips drifted, counting every goals line
# (49) while tapping it asked for only 2.5 (43).
#
# AND IT CANNOT HIDE A REAL PICK EVEN IF IT GOES STALE -- see _applicable_markets_by_sport,
# which unions this with whatever actually produced a count and warns when the two disagree.
# So the day basketball gains a totals model, its chip appears on its own and the warning says
# to come and update this map.
MARKETS_BY_SPORT: dict[str, tuple[str, ...]] = {
    "football": MARKET_FAMILIES,
    "nba": ("h2h",),
    "tennis": ("h2h",),
}


def shows_a_pick(status: FixtureStatus) -> bool:
    """Whether the feed will DISPLAY a pick for a fixture in this status.

    POSTPONED fixtures get their best_pick and all_market_picks nulled on the way out -- there
    is nothing to back on a match that is not being played, and showing a pre-postponement pick
    as though it were live is a real report this project fixed once already.

    IT HAS TO BE ASKED IN TWO PLACES, which is why it is a function. The chips counted a
    postponed fixture that the response then nulled, so the double-chance chip promised 20 and
    the feed showed 19 -- measured in production on 2026-11-03, on Northampton v Oldham. A count
    that disagrees with what tapping it returns is the one thing these chips must never do.
    """
    return status != FixtureStatus.POSTPONED


def _bump(counts: dict[str, dict[str, int]], sport: str | None, family: str) -> None:
    """One fixture's qualifying family, recorded against its sport. A fixture whose sport
    could not be resolved is counted under "" rather than dropped -- it still has a real pick,
    and the client pools unknown keys into its all-sports view."""
    bucket = counts.setdefault(sport or "", {})
    bucket[family] = bucket.get(family, 0) + 1


def _pooled_counts(counts_by_sport: dict[str, dict[str, int]]) -> dict[str, int]:
    """Every family summed across sports: the pre-sport-breakdown shape, kept because
    `counts` is published and a client that ignores the breakdown must keep working."""
    pooled = {family: 0 for family in MARKET_FAMILIES}
    for bucket in counts_by_sport.values():
        for family, count in bucket.items():
            pooled[family] = pooled.get(family, 0) + count
    return pooled


def _applicable_markets_by_sport(
    counts_by_sport: dict[str, dict[str, int]],
) -> dict[str, list[str]]:
    """The market chips each sport should be offered, in MARKET_FAMILIES display order.

    Declared set UNION anything that actually counted, which is the fail-safe direction: a
    stale map can add a useless chip but can never hide a market that has real picks in it.
    An undeclared family with a real count is logged, because that is the moment the map is
    wrong and nothing else would say so.

    A sport absent from MARKETS_BY_SPORT gets every family, matching offers_corners' own
    "an unknown league returns True" default -- withholding a market from a newly-added sport
    is a worse failure than showing it and finding out.
    """
    sports = set(MARKETS_BY_SPORT) | set(counts_by_sport)
    applicable: dict[str, list[str]] = {}
    for sport in sports:
        declared = set(MARKETS_BY_SPORT.get(sport, MARKET_FAMILIES))
        produced = {family for family, count in counts_by_sport.get(sport, {}).items() if count > 0}
        undeclared = produced - declared
        if undeclared:
            logger.warning(
                "market_chip_map_stale sport=%s undeclared=%s "
                "(MARKETS_BY_SPORT needs updating; the chips are showing it anyway)",
                sport,
                sorted(undeclared),
            )
        allowed = declared | produced
        applicable[sport] = [f for f in MARKET_FAMILIES if f in allowed]
    return applicable


def _surviving_candidates(
    candidates: list, *, sport_slug: str | None = None, is_settled: bool = False
) -> list:
    """OUR guards, applied once. Everything here is a judgement the PRODUCT makes about whether
    a pick is worth showing at all; nothing here is the user's to dial.

    SPLIT OUT ON 2026-09-09 SO IT CAN BE FROZEN. The kickoff freeze stored a single winner
    computed with no thresholds, and the user's sliders then rejected it -- with no swap-in,
    because the floors filter CANDIDATES rather than the winner. Reported as the day's card
    dropping 12 to 5, with Barcelona v Feyenoord (1X at 92%, priced 1.02) among the losses;
    measured, 7 of the 8 lost cards had a qualifying alternative sitting right behind.

    The fix is to freeze THIS list rather than its winner: our guards are settled at kickoff and
    can never rewrite a published card, while the user's sliders keep choosing among what
    survived them. See app/predictions/pick_freeze.py.
    """
    return [
        c
        for c in candidates
        if c.probability is not None
        # A pick at or below its market's base rate is the league average with a percentage
        # sign on it, not a prediction about THIS fixture.
        and (
            (edge := _edge_over_base_rate(c, sport_slug)) is None or edge >= MIN_EDGE_OVER_BASE_RATE
        )
        # A vector that was mostly missing at inference time cannot say anything about THIS
        # fixture, however confident the number looks. See MIN_FEATURE_COMPLETENESS.
        #
        # A settled fixture is judged against the floor that applied WHEN IT WAS LIVE rather
        # than exempted outright -- see SETTLED_FEATURE_COMPLETENESS_FLOOR for why the outright
        # exemption overshot and surfaced picks nobody was ever shown.
        and (
            c.feature_completeness is None
            or c.feature_completeness >= _completeness_floor_for(c, is_settled)
        )
    ]


def _rank_survivors(candidates: list, *, min_probability: float | None, min_odds: float | None):
    """THE USER'S sliders, then the choice. Assumes OUR guards already ran.

    Shared by the live path and the frozen one so the two cannot rank differently -- the exact
    class of drift that had the Live tab and the feed showing different picks for one fixture.
    """
    candidates = [
        c
        for c in candidates
        if (min_probability is None or c.probability >= min_probability)
        # A candidate with NO price is deliberately kept. An odds floor is unanswerable for a
        # sport with no odds coverage (tennis), and the earlier "no odds fails the floor" rule
        # made every upcoming tennis fixture vanish the moment the slider moved off its minimum.
        and (min_odds is None or c.odds is None or c.odds >= min_odds)
    ]
    priced = [c for c in candidates if c.odds is not None]
    unpriced = [c for c in candidates if c.odds is None]
    trustworthy = [
        c for c in priced if c.probability - _implied_probability(c.odds) <= _max_edge_for(c.market)
    ]
    if trustworthy:
        return max(trustworthy, key=lambda c: c.probability)
    # Every priced candidate disagreed implausibly with the market. Rather than fall back to the
    # very picks the guard just rejected, fall back only to unpriced ones.
    if unpriced:
        return max(unpriced, key=lambda c: c.probability)
    return None


def _pick_best(
    candidates: list[_MarketCandidate],
    min_probability: float | None = None,
    sport_slug: str | None = None,
    is_settled: bool = False,
    min_odds: float | None = None,
) -> BestPick | None:
    """The best VALUE pick, not the most likely statement.

    Previously this returned the single highest-PROBABILITY candidate, which had two real,
    user-reported consequences:

      - The feed filled with near-identical "UNDER 3.5" picks (13 of 14 MLS cards in one
        screenshot). Under 3.5 goals is intrinsically an ~80% event, so on raw probability it
        beats any 1X2 (~50%) or double chance (~70%) candidate almost every time. That ranks
        by "what is most likely to be true", which is not the same question as "what is worth
        backing" — an 85% pick at 1.60 can be worse value than a 57% pick at 3.20.
      - Away/X2 picks were effectively invisible. Measured: on the 15 fixtures where the model
        genuinely favoured the away side, X2 surfaced 9/9 times in Brasileirão but 0/6 in
        MLS/CSL, because those leagues' inflated Over/Under probabilities outranked everything.

    Ranking by expected value fixes both, and the edge guard (see MAX_EDGE_OVER_MARKET) removes
    picks whose probability implausibly exceeds the market's — which matters because EV ranking
    alone would still reward an overconfident probability. The two work together: EV decides
    ordering, the guard decides trustworthiness.

    Candidates with no odds can be neither valued nor guarded, so they're ranked by probability
    as before — the only option for a sport with no odds coverage yet (tennis). Odds-bearing
    candidates are always preferred when any survive the guard.

    min_probability is applied HERE, before ranking, rather than to the winner afterwards.
    Ranking globally by EV and only then testing the floor silently discarded whole fixtures:
    the highest-EV candidate is often a high-odds/low-probability one (a real case from the
    test suite: corners OVER at 28% priced 3.50 beats corners UNDER at 72% priced 1.30 on EV),
    so the fixture's best pick would fail a 60% floor even though a perfectly good 72%
    candidate existed. Filtering first answers the question the user is actually asking —
    "the best VALUE among picks at least this likely" — instead of "the best value overall,
    then hide it if it isn't likely enough".

    That floor is now applied RELATIVE TO EACH MARKET'S BASE RATE rather than as one absolute
    number, because an absolute floor structurally selects for the least informative market.
    See MARKET_BASE_RATES: "under 3.5 at 68%" clears a 60% floor while sitting BELOW its own
    69.4% base rate, so it says nothing; a 57% home call sits 11 points above football's real
    home-win rate and says quite a lot, yet fails the same floor. Measured over every stored
    prediction, no h2h probability ever reached 0.60 at all, so an absolute 60% floor silently
    excluded the entire 1X2 market.

    A candidate whose market has no measured base rate is NOT dropped — we can't judge its
    informativeness, and discarding it silently would be worse than admitting that.

    is_settled judges a DECIDED fixture against SETTLED_FEATURE_COMPLETENESS_FLOOR — the floor
    that applied while it was live — instead of the current MIN_FEATURE_COMPLETENESS, and
    touches that guard ONLY.

    Reported by a user: a Hearts v Dundee Utd card from 2026-08-09 had shown under-10.5 corners
    at 2.05, the match finished 7-2 on corners so the pick WON, and days later the card carried
    no pick. Nothing about the fixture changed. The floor was raised 0.25 -> 0.35 on 2026-08-13,
    that prediction sits at 0.32, and best_pick is recomputed per request — so a guard tightened
    after the fact reached backwards and deleted a published result.

    THE BIAS IS THE ARGUMENT, not tidiness. Retroactive filtering is not neutral: sub-0.35
    picks measure 0.2857 accuracy against 0.5263 at or above it, so dropping them from history
    makes the visible track record BETTER than the real one. A history that improves every time
    a guard tightens is not a history. 21 picks over 14 days had been erased, 9 of them Scottish
    Premiership.

    SCOPED TO THIS ONE GUARD DELIBERATELY, after trying it the other way. Exempting the others
    was tried first, on the tidier-sounding principle that no bet-worthiness test belongs on a
    played match, and it rewrote history in the opposite direction:
      - lifting NO_DEMONSTRATED_SIGNAL_MARKETS put goals under-4.5 at 1.18 on the reported card
        in place of the corners pick the user actually saw;
      - lifting MIN_EDGE_OVER_BASE_RATE surfaced a 1X pick sitting BELOW its own base rate on a
        fixture that had been correctly hidden all along (caught by an existing test).
    ADDING a pick that was never shown is the same defect as removing one that was. So the
    exemption covers only the guard that actually tightened and erased, and MIN_EDGE_OVER_BASE_
    RATE / MAX_EDGE_OVER_MARKET / the barred-market rule still apply everywhere, unchanged.

    min_probability also still applies: it is the user's own visible control, and a card
    disappearing when they raise their own slider is that control working.

    HONEST LIMIT: this does NOT replay the card as shown, and cannot. Ranking still runs against
    today's odds, so a settled card shows what the model called rather than a reconstruction.
    Only pick_snapshots can do that, and it holds nothing before 2026-08-10 — the reported
    fixture is 08-09, so that particular card is genuinely unrecoverable. Snapshots are the
    long-term answer; this stops the tightening ratchet in the meantime."""
    # min_probability is an ABSOLUTE floor on the displayed probability, because that is what
    # the UI promises. An earlier version made it drive the informativeness requirement
    # instead, and the result was indefensible from the user's side: at a "75%" setting a pick
    # displaying 85% was hidden (only +0.156 over its 0.694 base rate) while one displaying 80%
    # was kept (+0.258 over its 0.542 base rate). A control labelled "minimum probability" must
    # filter on the number shown next to it, or it is lying.
    #
    # Informativeness is enforced SEPARATELY, as a fixed quality bar rather than something the
    # user dials. The two answer different questions - "how likely do you want it" versus "does
    # this pick say anything at all" - and conflating them made both incomprehensible.
    candidates = _surviving_candidates(candidates, sport_slug=sport_slug, is_settled=is_settled)
    candidates = [
        c
        for c in candidates
        if (min_probability is None or c.probability >= min_probability)
        # THE ODDS FLOOR FILTERS CANDIDATES, NOT THE WINNER, and that asymmetry was a real bug.
        #
        # min_probability has always been applied here, before the pick is chosen, on the
        # stated reasoning that it answers "the best pick AMONG ones at least this likely".
        # min_odds was applied afterwards to the single winner instead, so a fixture whose
        # top-probability pick priced at 1.06 vanished from the feed entirely -- even when a
        # 74% candidate at 1.48 was sitting right behind it. Measured on 45 upcoming fixtures:
        # at min_odds 1.2 eleven cards disappeared and TEN of them had another candidate over
        # 70% that cleared the floor.
        #
        # A candidate with NO price is deliberately kept. An odds floor is unanswerable for a
        # sport with no odds coverage (tennis), and the earlier "no odds fails the floor" rule
        # made every upcoming tennis fixture vanish the moment the slider moved off its minimum.
        and (min_odds is None or c.odds is None or c.odds >= min_odds)
    ]
    # "We have no pick we trust here" is a more honest answer than a confident-looking pick we
    # have just measured as untrustworthy, so None here means the caller drops the fixture.
    chosen = _rank_survivors(candidates, min_probability=None, min_odds=None)
    return None if chosen is None else _candidate_to_best_pick(chosen, with_drivers=True)


def _prediction_precedence(prediction: Prediction) -> tuple:
    """Which of a fixture's predictions the card should show.

    A REAL PRE-KICKOFF FORECAST ALWAYS BEATS A RETRODICTION, however much later the
    retrodiction was written. Picking purely by created_at -- which this did until 2026-08-16 --
    means running the retrodiction backfill silently REWRITES the pick on every past card that
    already had a genuine forecast.

    That is not hypothetical. Reported the day it happened: three WNBA cards from Friday, all
    winners, came back as a different set with a loss among them. Las Vegas Aces v Washington
    Mystics 83-76 had been HOME 0.64 (a win) and became AWAY 0.85 (a loss) -- same fixture, same
    score, a pick the user never saw. Locally that league held 16 PRE_MATCH predictions and 22
    RETRODICTION ones, and the newer rows won.

    Retrodiction exists to fill fixtures that never had a forecast, not to restate ones that
    did. Within the same kind the newest row still wins, which is how a forecast revised as
    injuries and odds landed keeps its final pre-kickoff value.
    """
    return (prediction.kind == PredictionKind.PRE_MATCH, prediction.created_at)


async def _bulk_best_picks(
    db: AsyncSession,
    fixture_ids: list,
    market: str | None = None,
    line: float | None = None,
    min_probability: float | None = None,
    min_odds: float | None = None,
    with_survivors: bool = False,
    with_market_counts: bool = False,
    pickless_fixture_ids: set | None = None,
) -> tuple:
    """Computes each fixture's single best pick, drawn from ACROSS every market (h2h, double
    chance, Over/Under goals, Over/Under corners) by default — per the user's explicit ask
    that the feed surface "the best odds with the highest probability of winning" regardless
    of which market that lives in, not just home/draw/away. Pass `market` (+`line` for the two
    totals markets) to restrict to one specific market instead (mirrors GET /picks's own
    market/line params). One bulk query each for odds and predictions rather than a
    per-fixture round trip. Unlike /picks, this never filters fixtures out by odds
    threshold on its own — every fixture that has a real prediction gets a best_pick entry,
    odds or not; GET /fixtures's own min_probability/min_odds params do that filtering.

    ALSO returns every real candidate across all four markets per fixture (ignoring the
    market/line restriction — that only applies to the single best_pick), so a past fixture
    can show a full win/loss breakdown across every market, not just its single best pick —
    per the user's explicit ask: "I need all markets predicted in the past to still be
    shown... Over and Under, double chances, corners. Everything should be shown."."""
    if not fixture_ids:
        # THE SHAPE HAS TO MATCH THE FLAGS, and it did not: this returned a 2-tuple whatever was
        # asked for, so list_fixtures -- which always asks for counts -- raised
        # "not enough values to unpack" on any day with no fixtures. A live HTTP 500 in
        # production, reachable by stepping the date strip onto an empty day, found while
        # testing something else entirely.
        empty: tuple = ({}, {})
        if with_survivors:
            empty += ({},)
        if with_market_counts:
            empty += ({},)
        return empty

    # Reduced to one current price per bookmaker IN THE DATABASE, not in Python: this page's
    # fixtures carried 120,817 append-only snapshots on the dev database and loading them all
    # cost 2.8-4.4s per render. See app/odds/service.py for why composing the SQL reduction
    # with the Python one below is equivalent to running the Python one alone.
    #
    # Grouped by the DB's own market value ("h2h"/"double_chance"/"total"/"corners_total") —
    # _all_market_candidates looks up using these same raw values, not the client-facing
    # "goals_total" label (that translation only matters for the `market` query param below).
    odds_by_fixture_market = await current_odds_by_fixture_market(db, fixture_ids)
    # Odds are append-only snapshots, so without this the "best" price is a high-water mark
    # over the fixture's whole price history rather than one a user could still take. Measured
    # on 119 real fixtures: 28% overstated, by 5.89% on average. See latest_price_per_bookmaker.
    # Retained on top of the SQL reduction as the authority on the exact dedup semantics.
    odds_by_fixture_market = {
        key: latest_price_per_bookmaker(rows) for key, rows in odds_by_fixture_market.items()
    }

    # Which sport each fixture belongs to, so the base-rate gate uses that sport's own rates
    # rather than football's (see BASE_RATES_BY_SPORT — tennis "home" wins 62% of the time,
    # against football's 45.8%, so the wrong table admits picks that say less than nothing).
    # The Fixture rows themselves are needed for the corners reference, which keys off both
    # team ids and the kickoff time, so both come from one query.
    fixture_rows = (
        await db.execute(
            select(Fixture, Sport.slug, League.slug)
            .join(Sport, Sport.id == Fixture.sport_id)
            .join(League, League.id == Fixture.league_id)
            .where(Fixture.id.in_(fixture_ids))
        )
    ).all()
    sport_by_fixture: dict = {fixture.id: sport for fixture, sport, _ in fixture_rows}
    # Needed for the corners-availability rule: whether this league can settle a corners pick at
    # full time at all. See corners_availability.py.
    league_by_fixture: dict = {fixture.id: league for fixture, _, league in fixture_rows}
    # A decided fixture is reviewed, not backed — see _pick_best's is_settled. POSTPONED is not
    # settled: it has no result, and list_fixtures already nulls its best_pick outright.
    settled_fixtures: set = {
        fixture.id for fixture, _, _ in fixture_rows if fixture.status == FixtureStatus.COMPLETED
    }
    reference_corners = await bulk_corners_reference(
        db, [fixture for fixture, _, _ in fixture_rows]
    )

    prediction_rows = (
        (await db.execute(select(Prediction).where(Prediction.fixture_id.in_(fixture_ids))))
        .scalars()
        .all()
    )
    latest_prediction_by_fixture: dict = {}
    for p in prediction_rows:
        existing = latest_prediction_by_fixture.get(p.fixture_id)
        if existing is None or _prediction_precedence(p) > _prediction_precedence(existing):
            latest_prediction_by_fixture[p.fixture_id] = p

    # What the shown probability MOVED FROM. run_predictions appends rather than overwrites, so
    # a fixture re-predicted as odds and features landed carries its own history and this needs
    # no new table. Compared on the 1X2/home probability rather than the final pick's own
    # market, because the market can itself change between revisions -- this answers "has our
    # read of this fixture moved", which is the question a user is really asking when a card
    # reads differently from yesterday.
    # Grouped in ONE pass rather than rescanned per fixture. The first version of this filtered
    # the whole prediction list inside the per-fixture loop, which is O(fixtures x predictions):
    # tolerable for a 50-fixture feed page, but it made a 5,000-fixture analysis run scan tens
    # of millions of rows and got the container OOM-killed. Cheap to write correctly, expensive
    # to leave.
    predictions_by_fixture: dict = {}
    for p in prediction_rows:
        predictions_by_fixture.setdefault(p.fixture_id, []).append(p)

    previous_probability_by_fixture: dict = {}
    for fixture_id, current in latest_prediction_by_fixture.items():
        if current.home_prob is None or current.created_at is None:
            continue
        earlier = [
            p
            for p in predictions_by_fixture.get(fixture_id, ())
            if p.id != current.id
            and p.created_at is not None
            and p.created_at < current.created_at
            and p.home_prob is not None
        ]
        if not earlier:
            continue
        most_recent = max(earlier, key=lambda p: p.created_at)
        if abs(most_recent.home_prob - current.home_prob) >= MIN_REPORTABLE_PROBABILITY_MOVE:
            previous_probability_by_fixture[fixture_id] = most_recent.home_prob

    # THE CARD IS FROZEN AT KICKOFF AND IS READ FROM HERE ON, never recomputed. Loaded before
    # the loop so a frozen fixture short-circuits BEFORE any guard, floor or market bar runs --
    # those are exactly what rewrote 19% of published cards in five days, and a check placed
    # after them would still let a later bar delete a pick a user had already acted on.
    #
    # all_market_picks is deliberately NOT frozen: it is a per-market breakdown for reviewing a
    # result, not the promise the product made, and nothing renders it as a recommendation.
    from app.predictions.pick_freeze import apply_frozen, frozen_picks_for

    frozen_by_fixture = await frozen_picks_for(db, list(fixture_ids))

    best_picks: dict = {}
    all_picks: dict = {}
    # Only built when the freeze asks for it -- see FrozenPick.candidates. Every other caller
    # pays nothing for it.
    survivors: dict = {}
    # KEYED BY SPORT, because the feed is fetched WITHOUT a sport filter and narrowed on
    # the client (see the queryFn comment in mobile's picks screen). A pooled count was
    # therefore wrong for the selection on screen: with Tennis showing, the double-chance
    # chip read football's 85 and delivered nothing. The client sums the sports it is
    # showing, exactly as it already filters the fixtures themselves.
    market_counts: dict[str, dict[str, int]] = {}
    # Fixtures whose pick the RESPONSE will null regardless of what is computed here -- see
    # shows_a_pick. Passed in because the caller already holds each row's status and this
    # function is given only ids.
    pickless = pickless_fixture_ids or set()
    for fixture_id, prediction in latest_prediction_by_fixture.items():
        odds_by_market = {
            db_market: odds_by_fixture_market.get((fixture_id, db_market), [])
            for db_market in ("h2h", "double_chance", "total", "corners_total")
        }
        candidates = _all_market_candidates(
            prediction, odds_by_market, reference_corners.get(fixture_id)
        )
        # Stamped on every candidate rather than only the winner, so all_market_picks carries
        # the same provenance as the headline pick.
        candidates = [
            dataclasses.replace(
                c,
                as_of=prediction.created_at,
                previous_probability=previous_probability_by_fixture.get(fixture_id),
            )
            for c in candidates
        ]
        all_picks[fixture_id] = [_candidate_to_best_pick(c) for c in candidates]

        # A corners pick in a league that cannot settle corners at full time sits GREY through
        # the whole window users open the app in -- half a day, structurally, because
        # API-Football does not cover it and the second source lags ~12h. Measured per league;
        # see corners_availability.py, including how to switch this off entirely once a richer
        # provider is in place.
        #
        # Applied to settled fixtures too, matching NO_DEMONSTRATED_SIGNAL_MARKETS: it decides
        # which market wins the headline rather than deleting a fixture's pick, and it decides
        # it the same way on every day at once, so it creates no ratchet. Those cards fall back
        # to a market that settles from the score and can always be graded.
        if not offers_corners(league_by_fixture.get(fixture_id)):
            candidates = [c for c in candidates if c.market != "corners_total"]

        # And a side of a LINE, rather than a league: over-9.5 is calibrated on average and
        # overconfident exactly in the band picks are drawn from (claimed 0.69 vs actual 0.59
        # at predicted >= 0.65). See corners_availability.OVERSTATED_CORNER_SELECTIONS for the
        # measurement, and for why under-10.5 is deliberately untouched.
        candidates = [
            c
            for c in candidates
            if c.market != "corners_total" or corner_selection_is_publishable(c.selection, c.line)
        ]

        # Operator override, applying to ANY market for ANY league — including h2h and
        # double_chance, which have no measured gate of their own. Kept separate from the two
        # gates above so a human decision can never be mistaken for a measurement, nor silently
        # overwritten by re-running one. Applies to settled fixtures too, matching both gates
        # above: it decides which market wins the headline rather than deleting a pick, and it
        # decides it the same way on every day at once, so it creates no ratchet.
        operator_suppressed = suppressed_markets_for(league_by_fixture.get(fixture_id))
        if operator_suppressed:
            candidates = [c for c in candidates if c.market not in operator_suppressed]

        # BEFORE THE MARKET FILTER AND AFTER THE THREE GATES ABOVE, and both halves of that
        # are load-bearing.
        #
        # Before the market filter, because the counts exist to say what the markets the user
        # is NOT looking at contain; computing them after would zero every chip but the
        # selected one.
        #
        # After the gates, because those apply to an EXPLICIT request too -- and this was
        # snapshotted above them until 2026-11-03, so the chip counted corners picks that
        # tapping it then rejected. Measured in production on the day's real card: the chip
        # said 6 and filtering returned 2. Only the two gates inside the `else` below are
        # default-ranking-only, and those are the only two a chip tap is entitled to ignore.
        #
        # The local suite could not catch this: test_the_count_equals_what_filtering_actually
        # _returns runs against a dev database holding no priced football fixtures -- the same
        # blind spot that hid the frozen-card bug recorded in that same file.
        unfiltered_candidates = candidates
        if market and market != "all":
            candidates = [
                c for c in candidates if c.market == market and (line is None or c.line == line)
            ]
        else:
            # Only when no market was explicitly asked for. A caller naming goals_total wants
            # goals_total; what is barred is it winning the DEFAULT cross-market ranking.
            #
            # DELIBERATELY still applied to settled fixtures, unlike the guards in _pick_best,
            # and this was tried the other way first. Lifting it for settled fixtures put goals
            # under-4.5 at 1.18 on the reported Hearts v Dundee Utd card in place of the
            # corners pick the user actually saw — rewriting the past by ADDING rather than
            # removing. The distinction that matters: the guards in _pick_best DELETE a
            # fixture's pick outright, while this one only decides which market wins the
            # headline, and it decides that the same way on every day at once.
            #
            candidates = [c for c in candidates if c.market not in NO_DEMONSTRATED_SIGNAL_MARKETS]

            # DECOUPLED FROM THE BAR ABOVE, deliberately. This used to wrap it — the bar only
            # applied where offers_goals said no — which was right while the set held goals and
            # would be a silent bug now that it holds corners: a league cleared for goals would
            # have had its CORNERS pick let through as well.
            #
            # goals_availability.py flipped polarity on the same evidence and is now open by
            # default, so this excludes only a league whose own live signal has been revoked.
            if not offers_goals(league_by_fixture.get(fixture_id)):
                candidates = [c for c in candidates if c.market != "goals_total"]

        # Frozen wins outright. `continue` rather than falling through, so nothing below can
        # reconsider a card that has already been published.
        settled = fixture_id in settled_fixtures
        if with_survivors or with_market_counts:
            # SURVIVORS USE THE NARROWED LIST, counts use the wide one, and conflating them
            # let a card GAIN a pick: survivors are what the freeze stores, so feeding it
            # candidates the default feed bars would publish a corners pick on a card that
            # never showed one. Caught by test_a_card_that_showed_no_pick_cannot_gain_one.
            guarded = _surviving_candidates(
                candidates, sport_slug=sport_by_fixture.get(fixture_id), is_settled=settled
            )
            # Each family is counted as though the user had ASKED for it, because tapping a
            # chip is exactly that -- an explicit request, which this codebase already treats
            # as different from a market winning the default ranking. So the two
            # default-ranking-only gates (NO_DEMONSTRATED_SIGNAL_MARKETS, offers_goals) do not
            # apply here and the chip's number matches what tapping it returns.
            #
            # THE THREE GATES THAT DO APPLY TO AN EXPLICIT REQUEST ARE ALREADY IN THIS LIST,
            # because the snapshot now sits below them -- see the comment there. Counting above
            # them made the corners chip promise 6 picks and deliver 2.
            countable = _surviving_candidates(
                unfiltered_candidates,
                sport_slug=sport_by_fixture.get(fixture_id),
                is_settled=settled,
            )
            if with_survivors:
                survivors[fixture_id] = guarded

        frozen = frozen_by_fixture.get(fixture_id)
        if frozen is not None:
            # THE SLIDERS ARE PASSED IN, not applied to the winner afterwards. min_odds is
            # withheld for a settled fixture for the same reason it always was -- see below.
            # `is not None`, NOT truthiness. An EMPTY list is a real record -- "nothing
            # survived our guards at kickoff" -- and collapsing it into NULL lets a card GAIN a
            # pick it never showed the moment a bar is lifted, which is the same defect as
            # losing one it did. Caught by test_a_card_that_showed_no_pick_cannot_gain_one.
            # min_odds IS applied to a settled fixture here, unlike the live path below, and
            # the reason it can now be is the freeze itself. The old rule withheld it because
            # ranking ran against TODAY's candidates, so a slider would have changed which pick
            # the record showed -- inventing a pick nobody was shown. The candidate set is fixed
            # at kickoff now, so choosing among it is choosing from the menu that was really
            # there. Withholding the floor instead only let the response filter DELETE the card:
            # Barcelona v Feyenoord froze at 1X 92% priced 1.02, and rather than yield to the
            # goals line behind it the whole card disappeared.
            if frozen.candidates is not None:
                shown = apply_frozen(
                    BestPick,
                    frozen,
                    min_probability=min_probability,
                    min_odds=min_odds,
                    market=market,
                    line=line,
                )
            else:
                # A ROW FROM THE WINNER-ONLY VERSION, which recorded no candidate set. There is
                # genuinely nothing stored to choose among, so the honest fallback is the
                # pre-freeze behaviour: rank today's guarded candidates against the user's own
                # sliders. Serving the stored winner instead is what deleted 7 of 8 cards on
                # 2026-09-09, because a slider can only reject a lone winner, never swap it.
                #
                # TRANSITIONAL AND SELF-LIMITING: these rows regain their guarantee the moment
                # backfill_frozen_candidates reaches them, and no NEW row is ever written
                # without a candidate set. It runs on the worker; this keeps the feed correct
                # meanwhile, because the API redeploys reliably and the worker has twice now
                # lagged it by the better part of an hour.
                chosen = _rank_survivors(
                    _surviving_candidates(
                        candidates,
                        sport_slug=sport_by_fixture.get(fixture_id),
                        is_settled=settled,
                    ),
                    min_probability=min_probability,
                    min_odds=min_odds,
                )
                shown = None if chosen is None else _candidate_to_best_pick(chosen)
            if shown is not None:
                best_picks[fixture_id] = shown
            if with_market_counts and fixture_id not in pickless:
                # THE SAME SELECTION PER FAMILY, over the FROZEN list rather than today's.
                # Counting the frozen winner's own family instead was wrong by 5 cards in
                # production: a filter narrows the frozen candidates and can surface a
                # DIFFERENT one of them, exactly as a slider can.
                for family in MARKET_FAMILIES:
                    in_family = apply_frozen(
                        BestPick,
                        frozen,
                        min_probability=min_probability,
                        min_odds=min_odds,
                        market=family,
                        line=MARKET_CHIP_LINES.get(family),
                    )
                    if in_family is not None:
                        _bump(market_counts, sport_by_fixture.get(fixture_id), family)
            continue

        best = _pick_best(
            candidates,
            min_probability=min_probability,
            sport_slug=sport_by_fixture.get(fixture_id),
            is_settled=settled,
            # NOT applied to a decided fixture. On an upcoming card the floor picks between
            # candidates a user could still back; on a settled one it would change WHICH pick
            # the record shows depending on where a slider happens to sit -- inventing a pick
            # nobody was shown, the same defect as the completeness floor surfacing a hidden
            # pick once a match ended. A settled card keeps its own pick and is filtered by the
            # caller exactly as before.
            min_odds=None if settled else min_odds,
        )
        if best is not None:
            best_picks[fixture_id] = best
        if with_market_counts and fixture_id not in pickless:
            # THE SAME SELECTION, restricted to one family at a time, so a chip's count and
            # what the filter actually returns cannot disagree. Re-ranking rather than reading
            # `best`'s own market: an upcoming card filtered to goals shows its best GOALS
            # pick, which is usually not the pick that won overall.
            for family in MARKET_FAMILIES:
                chip_line = MARKET_CHIP_LINES.get(family)
                in_family = [
                    c
                    for c in countable
                    if c.market == family and (chip_line is None or c.line == chip_line)
                ]
                if not in_family:
                    continue
                chosen = _rank_survivors(
                    in_family,
                    min_probability=min_probability,
                    min_odds=None if settled else min_odds,
                )
                if chosen is not None:
                    _bump(market_counts, sport_by_fixture.get(fixture_id), family)

    if with_survivors and with_market_counts:
        return best_picks, all_picks, survivors, market_counts
    if with_market_counts:
        return best_picks, all_picks, market_counts
    if with_survivors:
        return best_picks, all_picks, survivors
    return best_picks, all_picks


def _apply_feed_filters(
    stmt,
    *,
    sport_slug: str | None,
    league_slug: str | None,
    status_filter,
    date_from,
    date_to,
    limit: int,
    offset: int,
):
    """The feed's own row selection, shared so the market-count chips cannot describe a
    different set of fixtures from the one they sit above.

    Extracted when the counts endpoint arrived: a second copy of these filters would drift the
    first time a suppression rule changed, and the chips would then promise picks the feed
    does not contain.
    """
    if not league_slug and SUPPRESSED_LEAGUES:
        stmt = stmt.where(
            or_(
                League.slug.not_in(SUPPRESSED_LEAGUES),
                Fixture.status == FixtureStatus.COMPLETED,
            )
        )
    # The stronger form: hides settled fixtures too, so the league disappears entirely. Empty
    # by default and deliberately so — see the set's own comment for why hiding a league's
    # history is a worse default than hiding only what a user could still act on.
    if not league_slug and SUPPRESSED_LEAGUES_INCLUDING_HISTORY:
        stmt = stmt.where(League.slug.not_in(SUPPRESSED_LEAGUES_INCLUDING_HISTORY))
    if sport_slug:
        stmt = stmt.where(Sport.slug == sport_slug)
    if league_slug:
        stmt = stmt.where(League.slug == league_slug)
    if status_filter:
        stmt = stmt.where(Fixture.status == status_filter)
    if date_from:
        stmt = stmt.where(Fixture.kickoff_utc >= date_from)
    if date_to:
        stmt = stmt.where(Fixture.kickoff_utc <= date_to)
    stmt = stmt.order_by(Fixture.kickoff_utc).limit(limit).offset(offset)
    return stmt


@router.get("/fixtures", response_model=list[FixtureSummary])
async def list_fixtures(
    response: Response,
    sport_slug: str | None = None,
    league_slug: str | None = None,
    status_filter: FixtureStatus | None = Query(None, alias="status"),
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    # market/line/min_probability/min_odds are all optional and default to "no filtering,
    # combined-best-pick" — existing callers (e.g. the Live tab's status="live" query) that
    # omit them keep getting every fixture with an unfiltered best_pick, exactly as before.
    # The Picks feed is the one caller that opts into all four to get "only fixtures whose
    # best pick — drawn from every market — clears both a probability and an odds floor".
    market: str | None = Query(None, pattern="^(all|h2h|double_chance|goals_total|corners_total)$"),
    line: float | None = Query(None),
    min_probability: float | None = Query(None, ge=0.0, le=1.0),
    min_odds: float | None = Query(None, ge=1.0, le=1000.0),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
):
    if market in _VALID_LINES_BY_MARKET:
        valid_lines = _VALID_LINES_BY_MARKET[market]
        if line is None:
            # DEFAULTED RATHER THAN REJECTED, so the client never needs its own copy of the
            # line. A chip stands for a market FAMILY; making the caller name a line meant
            # mobile hardcoding {goals: 2.5, corners: 9.5}, which is precisely how the count
            # and the filter drifted apart (the chip counted every goals line and tapping it
            # asked for 2.5). The server owns the line, counts it, and applies it.
            #
            # /picks keeps its 422: that is a programmatic endpoint where guessing a line a
            # caller did not ask for would be worse than telling them.
            line = MARKET_CHIP_LINES[market]
        if line not in valid_lines:
            raise HTTPException(
                422, detail=f"market={market!r} only supports line in {valid_lines}"
            )
    elif line is not None:
        raise HTTPException(422, detail=f"`line` is not applicable to market={market!r}")

    stmt = _fixture_query()
    # A fixture the provider WITHDREW is hidden; one it explicitly called off is not. Both are
    # POSTPONED, but they mean different things to a user: a called-off match was real and is
    # worth telling them about, while a withdrawn one was never a scheduled match at all. The
    # case this was built for produced 33 grey cards for a provisional tennis draw that never
    # existed, burying the day's two genuine picks. Detail (`GET /fixtures/{id}`) still serves
    # them, so an existing deep link does not break.
    stmt = stmt.where(Fixture.withdrawn.is_(False))
    # A league withheld from the feed entirely (see league_availability.py) hides only its
    # UNDECIDED fixtures. Settled ones keep their result and verdict: hiding those would
    # silently improve the visible track record by deleting the losses that prompted the
    # suppression, which is the retroactive-filtering bias the settled-fixture exemption in
    # _pick_best exists to prevent. An explicit league_slug request is still honoured, so a
    # deep link or a direct query into a suppressed league keeps working.
    stmt = _apply_feed_filters(
        stmt,
        sport_slug=sport_slug,
        league_slug=league_slug,
        status_filter=status_filter,
        date_from=date_from,
        date_to=date_to,
        limit=limit,
        offset=offset,
    )

    rows = (await db.execute(stmt)).all()
    fixture_ids = [row[0].id for row in rows]
    # COUNTS RIDE ALONG, because a second request for them cost as much as this one. Measured
    # against production: /fixtures takes ~13.5s, so the separate /fixtures/market-counts call
    # doubled every filter change to ~27s and read to the user as the filter failing. They are
    # computed in this same loop, so carrying them here is free.
    best_picks, all_picks, counts = await _bulk_best_picks(
        db,
        fixture_ids,
        market=market,
        line=line,
        min_probability=min_probability,
        min_odds=min_odds,
        with_market_counts=True,
        pickless_fixture_ids={r[0].id for r in rows if not shows_a_pick(r[0].status)},
    )
    # A HEADER rather than an envelope: this route's response_model is a bare list, and
    # wrapping it would break every existing caller for a number one screen needs.
    response.headers["X-Market-Counts"] = json.dumps(
        {
            "counts": _pooled_counts(counts),
            "counts_by_sport": counts,
            "applicable_by_sport": _applicable_markets_by_sport(counts),
            "lines": MARKET_CHIP_LINES,
        }
    )
    live_states = await _bulk_live_states(db, fixture_ids)
    _stamp_live_status(rows, best_picks, live_states)

    # A POSTPONED fixture never gets a best_pick/all_market_picks, regardless of whatever
    # Prediction row might already exist for it — showing "the model would have picked X" for
    # a game that isn't being played is exactly the misleading display the user reported
    # ("the postponed should be displayed in place of the original market prediction/
    # percentage/odd"). The mobile client renders a plain POSTPONED badge off `status` alone.
    summaries = [
        _to_summary(
            *row,
            best_pick=(best_picks.get(row[0].id) if shows_a_pick(row[0].status) else None),
            all_market_picks=(all_picks.get(row[0].id) if shows_a_pick(row[0].status) else None),
            live_state=live_states.get(row[0].id),
        )
        for row in rows
    ]
    if min_probability is None and min_odds is None:
        return summaries

    # A fixture with no qualifying pick at all (no best_pick, or one that doesn't clear the
    # floor(s)) is dropped from the response entirely — the user's own words: "the intention
    # is not to surface all the games... we just want the best odds with the highest
    # probability of winning."
    #
    # min_probability applies to COMPLETED fixtures too, per an explicit later user request
    # ("the probability and odd slider does not apply to the tennis records. Make it apply").
    # This deliberately narrows an earlier, broader exemption that had let every completed
    # fixture bypass both floors: that exemption was itself added in response to "Results of
    # past games are missing", but it went too far — reviewing past performance is more useful
    # when it's scoped to the picks you'd actually have taken at your own confidence bar,
    # rather than mixing in ones you'd have filtered out anyway.
    #
    # min_odds deliberately does NOT reject a pick that has no odds at all. An odds floor is
    # unanswerable for a sport with no odds coverage yet (tennis — BallDontLie's tennis /odds
    # is GOAT-tier gated, see app/adapters/factory.py), and the previous "no odds -> fails the
    # floor" rule made every upcoming tennis fixture silently invisible the moment the odds
    # slider moved off its minimum. Filtering on a price we don't have would hide real picks
    # rather than inform anyone; a real price, once ingested, is still filtered normally. The
    # narrow cost is that a football pick with genuinely no ingested price is no longer
    # excluded by an odds floor — rare in practice, since football odds coverage is real.
    #
    # POSTPONED fixtures stay fully exempt: they have no best_pick at all (the backend nulls it
    # out so a pre-postponement prediction can't be shown as if the game were still on), so
    # every branch below would drop them — exactly the bug the user reported.
    #
    # LIVE FIXTURES ARE EXEMPT TOO, added 2026-09-02 for a different reason worth stating.
    # Reported as "the live page read the same as the saved page — 1X @ 1.17", i.e. the Live tab
    # and the Picks feed showed DIFFERENT picks for one fixture. best_pick is recomputed per
    # request from the candidates that clear the caller's floors, and the Live tab passed none
    # at all, so a 1.17 price it ranked first was one the Picks feed had already excluded. Same
    # root cause as the watchlist receipt bug: one fixture, two callers, two answers.
    #
    # The fix is for the Live tab to pass the user's own floors, and this exemption is what
    # makes that safe. Without it a live match would VANISH from a live-scores screen because
    # its pick was too short-priced for the odds slider — a worse bug than the one being fixed.
    # A live match is being watched, not staked, so it is listed either way and simply carries
    # no pick badge when nothing clears the bar.
    def _clears(pick) -> bool:
        if pick is None:
            return False
        if min_probability is not None and pick.probability < min_probability:
            return False
        # An unpriced pick is deliberately never rejected -- see the note above on tennis.
        return not (min_odds is not None and pick.odds is not None and pick.odds < min_odds)

    filtered = []
    for summary in summaries:
        if summary.status in ("postponed", "live"):
            # LISTED EITHER WAY, BUT THE PICK STILL HAS TO CLEAR THE BAR, and until 2026-09-09
            # only the first half was true. Reported as "games with odds below this threshold
            # are presented on the cards", and reproduced: a LIVE fixture served a frozen 1.10
            # double chance at min_odds=1.2.
            #
            # TWO GUARDS THAT WERE EACH SAFE ALONE. This exemption (2026-09-02) skipped the
            # floors on the reasoning that _pick_best had already applied them to the
            # candidates -- true at the time. The kickoff freeze (2026-09-04) then made the
            # read path return a stored row and `continue` BEFORE _pick_best runs, so for a
            # started fixture nothing applied them at all. Neither change was wrong on its own;
            # the combination removed the only enforcement.
            #
            # Withholding the PICK rather than the FIXTURE is what keeps both properties: a
            # live-scores screen must never lose the match being played, and the odds slider
            # must never be shown a price it excluded.
            filtered.append(
                summary
                if _clears(summary.best_pick)
                else summary.model_copy(update={"best_pick": None})
            )
            continue
        pick = summary.best_pick
        if not _clears(pick):
            continue
        filtered.append(summary)
    return filtered


# Wall-clock the two PROVIDER-BACKED panels may consume on ONE detail request, together.
#
# MEASURED against the live provider rather than guessed. The football H2H panel is one call to
# /fixtures/headtohead (0.66s) plus one /fixtures/statistics per averaged meeting
# (5 x 0.52s = 2.58s), and _fetch_match_stats fetches the current fixture's own stats -- about
# 3.7s when the provider is healthy. 10s is ~2.7x that.
#
# WHAT IT BOUNDS IS THE PATHOLOGICAL CASE, which is far worse than the healthy one: those seven
# calls are SEQUENTIAL and each carries its own 15s httpx timeout, so one struggling provider
# could hold a user's detail request for up to 105 SECONDS with nothing to show for it. Both
# panels are cached (7 days for H2H, 30 for match stats), so a miss is uncommon -- but a miss
# landing on a slow provider is exactly when the screen hung, and a per-call timeout cannot
# bound a per-request total.
#
# Running out of budget costs the PANEL, not the page: the rest of the detail response is built
# from our own database and is unaffected. Nothing is cached on a timeout either, so the next
# view retries rather than inheriting a hole.
PANEL_BUDGET_SECONDS = 10.0


async def _panel_within_budget(make_coro, *, default, label: str, fixture_id, deadline: float):
    """Run one provider-backed panel, giving up rather than holding the whole request.

    ON ITS OWN SESSION, which is the load-bearing part rather than a tidiness choice.
    `asyncio.wait_for` CANCELS the coroutine it is waiting on, and a cancellation landing inside
    `db.execute` leaves that AsyncSession unusable -- while get_fixture goes on to call
    bulk_corners_reference on its own session after these two run. A dedicated session means a
    timeout can only discard a session nobody else holds.

    Safe because the panel functions read only loaded COLUMNS off `fixture` (external_id,
    home_team_id, away_team_id, kickoff_utc, league_id, status) and never a relationship, so
    they do not care which session loaded it. Checked across all nine panel functions rather
    than assumed -- a lazy relationship access here would raise on a foreign session.

    WARNING, not info: a panel that silently stops appearing looks like a provider having no
    data for this fixture, which is a normal and common state. Only a log line distinguishes
    "nothing to show" from "we gave up".
    """
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        logger.warning(
            "fixture_detail_panel_skipped_no_budget_left",
            extra={"panel": label, "fixture_id": str(fixture_id)},
        )
        return default
    try:
        async with async_session_factory() as panel_db:
            return await asyncio.wait_for(make_coro(panel_db), timeout=remaining)
    except TimeoutError:
        logger.warning(
            "fixture_detail_panel_timed_out",
            extra={
                "panel": label,
                "fixture_id": str(fixture_id),
                "budget_seconds": round(remaining, 2),
            },
        )
        return default


async def _fetch_head_to_head(
    db: AsyncSession, sport_slug: str, fixture: Fixture
) -> HeadToHeadResponse | None:
    """Real head-to-head history for the fixture detail screen's H2H panel — replaces the raw
    bookmaker-odds table per direct user request. Fetched live, at request time (not persisted,
    not precomputed at ingest) since this is a detail-screen-only concern, not something the
    Picks list needs to filter/sort on — a per-viewed-fixture cost, not a per-ingested-fixture
    one.

    All three sports now, each through its own provider, with the DEPTH THE PROVIDER ACTUALLY
    ALLOWS rather than a shape forced to match:

        football   5 rows   API-Football /fixtures/headtohead + /fixtures/statistics
        tennis     6 rows   BallDontLie /head_to_head (record) + /match_stats (serve/return)
        basketball 7 rows   API-Basketball /games + /games/statistics/teams. BallDontLie's
                            /stats is 401 at every tier we hold, so the NBA and WNBA are
                            joined to that provider by NAME to reach the same depth

    None, never a fabricated empty record, for two teams that have never met or a team with no
    external_id."""
    home_team = (
        await db.execute(select(Team).where(Team.id == fixture.home_team_id))
    ).scalar_one_or_none()
    away_team = (
        await db.execute(select(Team).where(Team.id == fixture.away_team_id))
    ).scalar_one_or_none()
    if not home_team or not away_team or not home_team.external_id or not away_team.external_id:
        return None

    league_slug = (
        await db.execute(select(League.slug).where(League.id == fixture.league_id))
    ).scalar_one_or_none()

    if sport_slug == "football":
        return await _football_head_to_head(home_team, away_team, fixture.kickoff_utc)
    if sport_slug in ("nba", "tennis"):
        # BASKETBALL IS TWO PROVIDERS UNDER ONE SPORT. The NBA and WNBA come from BallDontLie;
        # the European competitions come from API-Basketball with "ab:"-prefixed ids that
        # BallDontLie cannot parse. Routing them there raised a non-HTTP error that the panel's
        # own try/except did not catch, so the entire fixture screen returned 500 -- every
        # European basketball fixture, while the WNBA was fine.
        from app.adapters.api_basketball import BASKETBALL_LEAGUE_IDS

        if league_slug in BASKETBALL_LEAGUE_IDS:
            return await _api_basketball_head_to_head(
                league_slug, home_team, away_team, fixture.kickoff_utc
            )
        if sport_slug == "nba":
            # THE NBA AND WNBA GET THEIR BOX SCORES FROM THE OTHER PROVIDER TOO. BallDontLie's
            # /stats is 401 at every tier we hold, so through it this panel is one row -- the
            # final score -- while the Spanish ACB shows seven. API-Basketball has the box
            # score, and the clubs match by NAME (18 of 18, measured), so the richer panel is
            # reachable for the leagues users care most about.
            #
            # Falls through to BallDontLie when a club cannot be resolved, rather than
            # guessing: a wrong id returns a real, confident, WRONG head-to-head.
            enriched = await _basketball_head_to_head_by_name(
                league_slug, home_team, away_team, fixture.kickoff_utc
            )
            if enriched is not None:
                return enriched
        return await _balldontlie_head_to_head(
            sport_slug, league_slug, home_team, away_team, fixture.kickoff_utc
        )
    return None


def _meeting_rows(panel) -> list[MeetingRow]:
    """An adapter's past meetings, mapped for the Meetings tab.

    Shared by basketball and tennis, and delegating to football's own `_meeting_row` because
    all three adapters now return the SAME `H2HMeeting` -- api_football used to define its own
    identical copy, which is why this could not be shared before.

    The data was there all along: every one of these games is already fetched to compute the
    record and the averages, so surfacing them costs no extra request. The panel simply never
    carried them past the adapter boundary for anything but football.
    """
    return [_meeting_row(m) for m in panel.meetings]


async def _api_basketball_head_to_head(
    league_slug: str, home_team: Team, away_team: Team, kickoff: datetime
) -> HeadToHeadResponse | None:
    from app.adapters.api_basketball import fetch_h2h_panel

    try:
        panel = await fetch_h2h_panel(
            home_team.external_id, away_team.external_id, league_slug, kickoff
        )
    except httpx.HTTPError:
        logger.warning("H2H fetch failed for %s; rendering the fixture without it", league_slug)
        return None
    if panel is None:
        return None
    return HeadToHeadResponse(
        meetings_count=panel.meetings_count,
        home_wins=panel.home_wins,
        draws=panel.draws,
        away_wins=panel.away_wins,
        stats=[
            ComparisonStat(label=s.label, home=s.home, away=s.away, suffix=s.suffix)
            for s in panel.stats
        ],
        meetings=_meeting_rows(panel),
    )


async def _basketball_head_to_head_by_name(
    league_slug: str | None, home_team: Team, away_team: Team, kickoff: datetime
) -> HeadToHeadResponse | None:
    """The richer basketball panel for leagues whose fixtures come from BallDontLie.

    None -- never a partial guess -- when either club cannot be resolved in the other
    provider's namespace, so the caller falls back to the thin-but-correct BallDontLie panel.
    """
    from app.adapters.api_basketball import ID_PREFIX, fetch_h2h_panel, resolve_team_ids_by_name

    league = league_slug or "nba"
    try:
        resolved = await resolve_team_ids_by_name(league, [home_team.name, away_team.name])
    except httpx.HTTPError:
        logger.warning("Could not resolve %s clubs for the richer H2H panel", league)
        return None
    if home_team.name not in resolved or away_team.name not in resolved:
        return None
    try:
        panel = await fetch_h2h_panel(
            f"{ID_PREFIX}{resolved[home_team.name]}",
            f"{ID_PREFIX}{resolved[away_team.name]}",
            league,
            kickoff,
        )
    except httpx.HTTPError:
        return None
    if panel is None:
        return None
    return HeadToHeadResponse(
        meetings_count=panel.meetings_count,
        home_wins=panel.home_wins,
        draws=panel.draws,
        away_wins=panel.away_wins,
        stats=[
            ComparisonStat(label=st.label, home=st.home, away=st.away, suffix=st.suffix)
            for st in panel.stats
        ],
        meetings=_meeting_rows(panel),
    )


async def _balldontlie_head_to_head(
    sport_slug: str, league_slug: str | None, home_team: Team, away_team: Team, kickoff: datetime
) -> HeadToHeadResponse | None:
    """Basketball and tennis both come from BallDontLie, through different namespaces and very
    different endpoints — hence one branch per sport rather than one shared call."""
    if sport_slug == "tennis":
        from app.adapters.balldontlie_tennis import fetch_h2h_panel

        league = league_slug or "atp"
    else:
        from app.adapters.balldontlie import fetch_h2h_panel

        league = league_slug or "nba"

    try:
        panel = await fetch_h2h_panel(home_team.external_id, away_team.external_id, league, kickoff)
    except httpx.HTTPError:
        # The panel is an enrichment; a rate limit or an outage must not fail the whole
        # fixture screen. BallDontLie's NBA tier is 5 req/min, so this is a live possibility.
        logger.warning("H2H fetch failed for %s; rendering the fixture without it", sport_slug)
        return None
    if panel is None:
        return None
    return HeadToHeadResponse(
        meetings_count=panel.meetings_count,
        home_wins=panel.home_wins,
        draws=panel.draws,
        away_wins=panel.away_wins,
        stats=[
            ComparisonStat(label=s.label, home=s.home, away=s.away, suffix=s.suffix)
            for s in panel.stats
        ],
        meetings=_meeting_rows(panel),
    )


async def _football_head_to_head(
    home_team: Team, away_team: Team, kickoff: datetime
) -> HeadToHeadResponse | None:
    from app.adapters.api_football import H2HDetail, fetch_h2h_detail
    from app.core.redis import get_redis
    from app.fixtures.h2h_cache import get_cached_h2h, set_cached_h2h

    # Cached because this panel cost up to SIX live API calls on EVERY view (2-3s measured),
    # for facts that do not change until these two teams next meet. See h2h_cache.py.
    redis = get_redis()
    # The fixture's own date is part of the key: the panel is filtered to meetings BEFORE
    # this fixture, so a payload cached for one meeting of a pair is wrong for their next.
    as_of_key = kickoff.date().isoformat()
    hit, detail = await get_cached_h2h(
        redis, home_team.external_id, away_team.external_id, H2HDetail, as_of_key
    )
    if not hit:
        try:
            detail = await fetch_h2h_detail(home_team.external_id, away_team.external_id, kickoff)
        except httpx.HTTPError:
            # Quota exhaustion arrives here as APIFootballQuotaExceeded. The panel is an
            # enrichment; losing it must not fail the whole fixture screen, which is exactly
            # what happened when the daily allowance ran out.
            logger.warning("H2H fetch failed; rendering the fixture without the panel")
            return None
        await set_cached_h2h(redis, home_team.external_id, away_team.external_id, detail, as_of_key)
    if detail is None:
        return None

    # Football's named fields mapped onto the shared row shape. A row is omitted entirely when
    # NEITHER side has a value, rather than rendered as a pair of dashes.
    rows = [
        ("Goals", detail.avg_goals_home, detail.avg_goals_away, ""),
        ("Corners", detail.avg_corners_home, detail.avg_corners_away, ""),
        ("Total shots", detail.avg_shots_home, detail.avg_shots_away, ""),
        ("Shots on goal", detail.avg_shots_on_goal_home, detail.avg_shots_on_goal_away, ""),
        ("Possession", detail.avg_possession_home, detail.avg_possession_away, "%"),
    ]
    return HeadToHeadResponse(
        meetings_count=detail.meetings_count,
        home_wins=detail.home_wins,
        draws=detail.draws,
        away_wins=detail.away_wins,
        # Rounded here so the API is consistent across sports: the basketball and tennis
        # adapters already round, and football was emitting 7.666666666666667 for a mean of
        # three integers. The client rounds for display anyway, so this is about the payload
        # being readable rather than about what a user sees.
        stats=[
            ComparisonStat(
                label=label,
                home=None if home is None else round(home, 1),
                away=None if away is None else round(away, 1),
                suffix=suffix,
            )
            for label, home, away, suffix in rows
            if home is not None or away is not None
        ],
        meetings=[_meeting_row(meeting) for meeting in detail.meetings],
    )


def _meeting_row(meeting) -> MeetingRow:
    """One meeting, from either a freshly-fetched H2HMeeting or a cached dict.

    THE TWO SHAPES ARE REAL, not defensive coding. A cache hit rebuilds H2HDetail with
    `cls(**json.loads(raw))`, which restores the top-level fields but leaves `meetings` as the
    list of plain dicts json gave back — nested dataclasses do not reconstruct themselves. The
    cached form also carries `kickoff_utc` as an ISO string rather than a datetime; pydantic
    parses either, which is why this needs no date handling of its own.
    """
    fields = meeting if isinstance(meeting, dict) else dataclasses.asdict(meeting)
    return MeetingRow(**fields)


async def _fetch_match_stats(
    db: AsyncSession,
    sport_slug: str,
    league_slug: str | None,
    fixture: Fixture,
    live_state: FixtureLiveState | None,
) -> list[ComparisonStat]:
    """What actually happened in THIS match, so a settled prediction can be read against the
    result rather than taken on trust.

    The card already shows a tick or a cross; this is the evidence behind it. A corners pick
    that settled at 9 and one that settled at 14 both render as one green tick, and only one of
    them was close.

    COMPLETED FIXTURES ONLY, and that gate is load-bearing rather than cosmetic: the rows are
    cached for 30 days on the grounds that a played match's statistics are immutable, which
    stops being true the moment a live fixture is allowed in -- it would freeze a score
    mid-match. See match_stats_cache.py.

        football   4 rows   API-Football /fixtures/statistics, plus goals from our own settled
                            live_state (already stored, so no call is spent on it)
        tennis     6 rows   BallDontLie /match_stats -- the same serve and return measures the
                            H2H panel shows, for this one match
        basketball 7 rows   API-Basketball /games/statistics/teams, plus points from our own
                            settled live_state. BallDontLie's /stats is 401, which was once
                            read as "no box score exists" -- it does, at the other provider

    Returns [] rather than raising for every unhappy path -- an unplayed fixture, a provider
    outage, a competition with no published statistics. The panel is an enrichment; losing it
    must not fail the fixture screen, which is exactly what the H2H panel had to learn when a
    daily quota ran out.
    """
    if (
        fixture.status != FixtureStatus.COMPLETED
        or not fixture.external_id
        or sport_slug not in ("football", "tennis", "nba")
    ):
        return []

    try:
        if sport_slug == "football":
            return await _football_match_stats(db, fixture, live_state)
        if sport_slug == "nba":
            return await _basketball_match_stats(db, league_slug, fixture, live_state)
        return await _tennis_match_stats(db, league_slug, fixture)
    except httpx.HTTPError:
        logger.warning("Match-stats fetch failed; rendering the fixture without the panel")
        return []


async def _cached_provider_payload(sport_slug: str, fixture_external_id: str, fetch):
    """Fetch-through cache for the PROVIDER'S answer about one completed match.

    Deliberately caches the raw provider payload rather than the rendered rows, because the
    rows are not purely remote: goals and corners are read from our own fixture_live_state,
    which keeps changing after the match. `_backfill_corners_from_thestatsapi` fills corner
    counts for up to seven days afterwards, and caching the finished panel would freeze that
    absence for the full 30-day TTL and permanently hide a count that arrived on day three.
    """
    from app.core.redis import get_redis

    redis = get_redis()
    hit, cached = await get_cached_match_stats(redis, sport_slug, fixture_external_id)
    if hit:
        return cached
    payload = await fetch()
    await set_cached_match_stats(redis, sport_slug, fixture_external_id, payload)
    return payload


async def _basketball_match_stats(
    db: AsyncSession,
    league_slug: str | None,
    fixture: Fixture,
    live_state: FixtureLiveState | None,
) -> list[ComparisonStat]:
    """The box score for one played basketball match.

    TWO WAYS IN, because basketball's fixtures come from two providers. The European leagues
    already carry an "ab:"-prefixed id, so the box score is one call. The NBA and WNBA carry a
    BallDontLie id that means nothing to the provider holding the statistics, so their match is
    resolved by DATE PLUS BOTH CLUB NAMES -- never one name, since a wrong game id returns a
    real, confident, wrong box score rather than an error.

    POINTS COME FROM OUR OWN live_state, not from the provider: it is already stored, so the
    row costs no call -- the same trick football uses for goals.
    """
    from app.adapters.api_basketball import (
        BASKETBALL_LEAGUE_IDS,
        ID_PREFIX,
        fetch_match_box_score,
        resolve_game_id,
        resolve_team_ids_by_name,
    )

    league = league_slug or "nba"
    home_team = (
        await db.execute(select(Team).where(Team.id == fixture.home_team_id))
    ).scalar_one_or_none()
    away_team = (
        await db.execute(select(Team).where(Team.id == fixture.away_team_id))
    ).scalar_one_or_none()
    if home_team is None or away_team is None:
        return []

    if league in BASKETBALL_LEAGUE_IDS:
        game_id = fixture.external_id.removeprefix(ID_PREFIX)
        home_provider_id = (home_team.external_id or "").removeprefix(ID_PREFIX)
    else:
        resolved = await resolve_team_ids_by_name(league, [home_team.name])
        if home_team.name not in resolved:
            return []
        home_provider_id = str(resolved[home_team.name])
        # Our own settled score, used to VERIFY the match rather than merely find it.
        expected = (
            (live_state.home_score, live_state.away_score)
            if live_state
            and live_state.home_score is not None
            and live_state.away_score is not None
            else None
        )
        game_id = await resolve_game_id(
            league, fixture.kickoff_utc, home_team.name, away_team.name, expected
        )
        if game_id is None:
            return []

    stats = await _cached_provider_payload(
        "nba",
        str(fixture.external_id),
        lambda: _box_score_payload(game_id, home_provider_id, fetch_match_box_score),
    )
    rows = [ComparisonStat(**row) for row in stats]
    # Points first, from our own settled score, so the panel leads with the number that
    # actually decided the pick.
    if live_state and live_state.home_score is not None and live_state.away_score is not None:
        rows.insert(
            0,
            ComparisonStat(
                label="Points",
                home=float(live_state.home_score),
                away=float(live_state.away_score),
            ),
        )
    return rows


async def _box_score_payload(game_id, home_provider_id: str, fetch) -> list[dict]:
    """Cacheable (JSON-safe) form of the provider's box score — dicts, not dataclasses, because
    this is what goes into Redis and comes back as plain JSON."""
    return [dataclasses.asdict(stat) for stat in await fetch(game_id, home_provider_id)]


async def _football_match_stats(
    db: AsyncSession, fixture: Fixture, live_state: FixtureLiveState | None
) -> list[ComparisonStat]:
    from app.adapters.api_football import fetch_match_stats

    async def fetch():
        stats_by_team = await fetch_match_stats(fixture.external_id)
        return {team_id: dataclasses.asdict(s) for team_id, s in stats_by_team.items()}

    stats_by_team = await _cached_provider_payload("football", fixture.external_id, fetch)
    home_team = (
        await db.execute(select(Team).where(Team.id == fixture.home_team_id))
    ).scalar_one_or_none()
    away_team = (
        await db.execute(select(Team).where(Team.id == fixture.away_team_id))
    ).scalar_one_or_none()
    return _football_stat_rows(
        stats_by_team.get(home_team.external_id) if home_team else None,
        stats_by_team.get(away_team.external_id) if away_team else None,
        live_state,
    )


def _football_stat_rows(
    home: dict | None, away: dict | None, live_state: FixtureLiveState | None
) -> list[ComparisonStat]:
    """Pure row assembly, split out from the fetch so it is testable without a provider, a
    database or Redis — the precedence rules below are the part worth pinning."""

    # Goals come from our OWN settled live_state, not from the statistics call: it is already
    # stored, it is what the tick or cross was graded against, and a panel that disagreed with
    # the score printed directly above it would be worse than no panel.
    rows: list[tuple[str, float | None, float | None, str]] = [
        (
            "Goals",
            live_state.home_score if live_state else None,
            live_state.away_score if live_state else None,
            "",
        ),
        (
            "Corners",
            _stat_or_stored(home, "corners", live_state, "home_corners"),
            _stat_or_stored(away, "corners", live_state, "away_corners"),
            "",
        ),
        ("Total shots", _stat(home, "shots"), _stat(away, "shots"), ""),
        ("Shots on goal", _stat(home, "shots_on_goal"), _stat(away, "shots_on_goal"), ""),
        ("Possession", _stat(home, "possession_pct"), _stat(away, "possession_pct"), "%"),
    ]
    return [
        ComparisonStat(label=label, home=home_value, away=away_value, suffix=suffix)
        for label, home_value, away_value, suffix in rows
        if home_value is not None or away_value is not None
    ]


def _stat(stats: dict | None, field: str) -> float | None:
    """stats is the cached provider payload, so a plain dict rather than a MatchStats — the
    cache round-trips through JSON and reviving the dataclass would buy nothing here."""
    value = stats.get(field) if stats else None
    return None if value is None else float(value)


def _stat_or_stored(stats: dict | None, field: str, live_state, stored_field: str) -> float | None:
    """Corners exist in two places and they must not disagree.

    fixture_live_state already holds the real counts, captured at settlement and, where
    API-Football never supplied them, backfilled from TheStatsAPI -- which is the only source
    for whole leagues (Veikkausliiga has 0% API-Football corner coverage). Those stored counts
    are also what graded the corners pick, so they win; the live call fills a gap rather than
    overriding a settled fact."""
    stored = getattr(live_state, stored_field, None) if live_state else None
    if stored is not None:
        return float(stored)
    return _stat(stats, field)


async def _tennis_match_stats(
    db: AsyncSession, league_slug: str | None, fixture: Fixture
) -> list[ComparisonStat]:
    from app.adapters.balldontlie_tennis import fetch_match_stat_panel

    home_team = (
        await db.execute(select(Team).where(Team.id == fixture.home_team_id))
    ).scalar_one_or_none()
    away_team = (
        await db.execute(select(Team).where(Team.id == fixture.away_team_id))
    ).scalar_one_or_none()
    if not home_team or not away_team or not home_team.external_id or not away_team.external_id:
        return []

    async def fetch():
        panel = await fetch_match_stat_panel(
            fixture.external_id,
            home_team.external_id,
            away_team.external_id,
            league_slug or "atp",
        )
        return [dataclasses.asdict(s) for s in panel]

    # Tennis has no local component the way football's goals and corners do -- every row comes
    # from /match_stats -- so here the cached payload IS the rows.
    rows = await _cached_provider_payload("tennis", fixture.external_id, fetch)
    return [ComparisonStat(**row) for row in rows]


async def _load_fixture_or_404(fixture_id: uuid.UUID, db: AsyncSession):
    stmt = _fixture_query().where(Fixture.id == fixture_id)
    row = (await db.execute(stmt)).first()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Fixture not found")
    return row


@router.get("/fixtures/market-counts", response_model=MarketCountsResponse)
async def get_market_counts(
    sport_slug: str | None = None,
    league_slug: str | None = None,
    status_filter: FixtureStatus | None = Query(None, alias="status"),
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    min_probability: float | None = Query(None, ge=0.0, le=1.0),
    min_odds: float | None = Query(None, ge=1.0, le=1000.0),
    limit: int = Query(200, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
):
    """Per-market counts for the feed's filter chips.

    A SEPARATE ENDPOINT RATHER THAN A FIELD ON /fixtures, because that route returns a bare
    list and adding an envelope would break every existing caller for a number only one
    screen needs. The client fetches it alongside the feed.

    TAKES THE SAME FILTERS AS THE FEED AND SHARES ITS ROW SELECTION (_apply_feed_filters), so
    the chips cannot describe a different set of fixtures from the list beneath them. It
    deliberately does NOT take `market`: the counts exist to show what the OTHER markets hold.

    Costs one query and no provider calls -- the counting runs over candidates the feed
    already assembles from stored predictions and odds.
    """
    stmt = _apply_feed_filters(
        _fixture_query().where(Fixture.withdrawn.is_(False)),
        sport_slug=sport_slug,
        league_slug=league_slug,
        status_filter=status_filter,
        date_from=date_from,
        date_to=date_to,
        limit=limit,
        offset=offset,
    )
    rows = (await db.execute(stmt)).all()
    fixture_ids = [row[0].id for row in rows]
    if not fixture_ids:
        # No fixtures still says which chips a sport should be OFFERED: applicability is a
        # property of the sport, not of today's card, so an empty day must not collapse the row.
        return MarketCountsResponse(
            total=0,
            counts={},
            applicable_by_sport=_applicable_markets_by_sport({}),
            lines=MARKET_CHIP_LINES,
        )
    _, _, counts = await _bulk_best_picks(
        db,
        fixture_ids,
        min_probability=min_probability,
        min_odds=min_odds,
        with_market_counts=True,
        pickless_fixture_ids={r[0].id for r in rows if not shows_a_pick(r[0].status)},
    )
    return MarketCountsResponse(
        total=len(fixture_ids),
        counts=_pooled_counts(counts),
        counts_by_sport=counts,
        applicable_by_sport=_applicable_markets_by_sport(counts),
        lines=MARKET_CHIP_LINES,
    )


@router.get("/fixtures/{fixture_id}", response_model=FixtureDetail)
async def get_fixture(fixture_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    fixture, sport_slug, league_slug, league_name, league_country, home_name, away_name = (
        await _load_fixture_or_404(fixture_id, db)
    )

    live_state_row = (
        await db.execute(select(FixtureLiveState).where(FixtureLiveState.fixture_id == fixture_id))
    ).scalar_one_or_none()

    odds_rows = _newest_odds_per_book(
        (await db.execute(select(Odds).where(Odds.fixture_id == fixture_id))).scalars().all()
    )

    prediction_rows = (
        (await db.execute(select(Prediction).where(Prediction.fixture_id == fixture_id)))
        .scalars()
        .all()
    )
    # Same precedence the feed uses, so the detail screen cannot disagree with the card it was
    # opened from -- see _prediction_precedence.
    latest_prediction = max(prediction_rows, key=_prediction_precedence, default=None)

    home_features = (
        await db.execute(
            select(TeamFeatures).where(
                TeamFeatures.fixture_id == fixture_id, TeamFeatures.team_id == fixture.home_team_id
            )
        )
    ).scalar_one_or_none()
    away_features = (
        await db.execute(
            select(TeamFeatures).where(
                TeamFeatures.fixture_id == fixture_id, TeamFeatures.team_id == fixture.away_team_id
            )
        )
    ).scalar_one_or_none()

    # ONE budget shared across both panels, not one each: what a user suffers is the total.
    # The second panel inherits whatever the first left, so a slow H2H cannot be followed by a
    # full fresh allowance for match stats.
    panel_deadline = time.monotonic() + PANEL_BUDGET_SECONDS
    head_to_head = await _panel_within_budget(
        lambda panel_db: _fetch_head_to_head(panel_db, sport_slug, fixture),
        default=None,
        label="head_to_head",
        fixture_id=fixture.id,
        deadline=panel_deadline,
    )
    match_stats = await _panel_within_budget(
        lambda panel_db: _fetch_match_stats(
            panel_db, sport_slug, league_slug, fixture, live_state_row
        ),
        default=[],
        label="match_stats",
        fixture_id=fixture.id,
        deadline=panel_deadline,
    )

    return FixtureDetail(
        **_to_summary(
            fixture,
            sport_slug,
            league_slug,
            league_name,
            league_country,
            home_name,
            away_name,
            live_state=(
                LiveStateResponse.model_validate(live_state_row, from_attributes=True)
                if live_state_row
                else None
            ),
        ).model_dump(),
        home_team_id=fixture.home_team_id,
        away_team_id=fixture.away_team_id,
        odds=[OddsLineResponse.model_validate(o, from_attributes=True) for o in odds_rows],
        # Same suppression as list_fixtures's best_pick/all_market_picks: a POSTPONED fixture
        # keeps whatever Prediction row was written before the postponement was known, but
        # showing it here would be exactly the misleading "original market prediction" the
        # user reported still being displayed for a game that isn't being played.
        prediction=(
            PredictionResponse(
                model_version=latest_prediction.model_version,
                home_prob=latest_prediction.home_prob,
                draw_prob=latest_prediction.draw_prob,
                away_prob=latest_prediction.away_prob,
                confidence_tier=latest_prediction.confidence_tier.value,
                expected_value=latest_prediction.expected_value,
                extra_markets=_build_extra_markets(
                    latest_prediction, (await bulk_corners_reference(db, [fixture])).get(fixture.id)
                ),
            )
            if latest_prediction and fixture.status != FixtureStatus.POSTPONED
            else None
        ),
        home_team_form=(
            TeamFeaturesResponse.model_validate(home_features, from_attributes=True)
            if home_features
            else None
        ),
        away_team_form=(
            TeamFeaturesResponse.model_validate(away_features, from_attributes=True)
            if away_features
            else None
        ),
        head_to_head=head_to_head,
        match_stats=match_stats,
    )


@router.get("/fixtures/{fixture_id}/live", response_model=LiveStateResponse)
async def get_fixture_live(fixture_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    live_state = (
        await db.execute(select(FixtureLiveState).where(FixtureLiveState.fixture_id == fixture_id))
    ).scalar_one_or_none()
    if live_state is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Fixture is not live")
    return LiveStateResponse.model_validate(live_state, from_attributes=True)


# Sports that have a league table at all. Tennis is absent BY NATURE, not by gap: there is no
# table in tennis, and its analogue is the tour ranking, which is a different panel.
_STANDINGS_SPORTS = {"football", "nba"}

# Column HEADINGS per sport, parallel to each row's `values`. Basketball cannot reuse
# football's because it has no draws, no goal difference, and -- measured -- the NBA and WNBA
# report `group.points` as 0, ranking on win-loss record instead. "PTS" there is a column of
# zeros.
_STANDINGS_COLUMNS = {
    "football": ["P", "GD", "PTS"],
    "nba": ["P", "DIFF", "W"],
}


def _standings_fetcher(sport_slug: str):
    """The provider that owns this sport's table.

    Basketball's comes from API-Basketball even for the NBA and WNBA, whose fixtures come from
    BallDontLie -- because BallDontLie CANNOT serve a table at any tier we hold (/standings is
    401 for both, measured alongside /stats and /season_averages). Routing the table elsewhere
    while everything else keeps its source is the whole reason STANDINGS_LEAGUE_IDS is separate
    from BASKETBALL_LEAGUE_IDS.
    """
    if sport_slug == "nba":
        from app.adapters.api_basketball import fetch_standings as basketball_standings

        return basketball_standings
    from app.adapters.api_football import fetch_standings as football_standings

    return football_standings


def _standings_values(sport_slug: str, row: dict) -> list[int]:
    if sport_slug == "nba":
        return [row["played"], row["goal_difference"], row["won"]]
    return [row["played"], row["goal_difference"], row["points"]]


def _normalise_club_name(name: str) -> str:
    """For matching a provider's table row to our own club row BY NAME.

    Needed because the id spaces genuinely differ: our NBA clubs carry BallDontLie ids and our
    WNBA clubs a "wnba:" prefix, while the table comes from API-Basketball's own namespace, so
    external_id can never match for those two leagues. Measured first rather than assumed --
    18 of 18 NBA clubs we hold match on name exactly.

    The trailing " W" is the one real discrepancy: API-Basketball names WNBA clubs "Minnesota
    Lynx W". Stripped rather than special-cased per club.
    """
    cleaned = name.strip()
    if cleaned.endswith(" W"):
        cleaned = cleaned[:-2]
    return cleaned.casefold()


@router.get("/fixtures/{fixture_id}/standings", response_model=StandingsResponse | None)
async def get_fixture_standings(fixture_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """The league table for this fixture's competition.

    HUNG OFF THE FIXTURE rather than the league, because that is how it is reached — from a
    fixture screen — and it saves the client resolving a league slug it does not otherwise hold.

    CACHED FOR A DAY. A table only moves when matches finish, and the alternative is one live
    call per fixture-detail open, which is the exact cost pattern the H2H cache exists to undo.
    Football only: no other sport this app serves has a league table at all.
    """
    from app.core.redis import get_redis
    from app.fixtures.standings_cache import get_cached_standings, set_cached_standings

    fixture = (
        await db.execute(select(Fixture).where(Fixture.id == fixture_id))
    ).scalar_one_or_none()
    if fixture is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Fixture not found")
    league = (
        await db.execute(select(League).where(League.id == fixture.league_id))
    ).scalar_one_or_none()
    sport = (
        await db.execute(select(Sport).where(Sport.id == fixture.sport_id))
    ).scalar_one_or_none()
    if league is None or sport is None or sport.slug not in _STANDINGS_SPORTS:
        return None

    redis = get_redis()
    hit, rows = await get_cached_standings(redis, league.slug)
    if not hit:
        try:
            fetched = await _standings_fetcher(sport.slug)(league.slug)
        except ValueError:
            # A league this adapter has no id for. Not an error — the same graceful gap every
            # other per-league call here degrades to.
            return None
        except httpx.HTTPError:
            # Same contract as the H2H panel: an enrichment must never fail the screen.
            logger.warning("Standings fetch failed for %s; omitting the table", league.slug)
            return None
        rows = [dataclasses.asdict(row) for row in fetched]
        await set_cached_standings(redis, league.slug, rows)
    if not rows:
        return None

    # ONE QUERY, not one per row: map the provider's team ids onto ours so each row can link to
    # that club's schedule. Teams are unique per (sport_id, external_id), so this is scoped to
    # the fixture's own sport — without that, a provider id shared with another sport's team
    # would resolve to the wrong club.
    external_ids = [row["team_external_id"] for row in rows]
    our_teams = (
        (
            await db.execute(
                select(Team).where(
                    Team.sport_id == fixture.sport_id,
                    or_(
                        Team.external_id.in_(external_ids),
                        # The NBA and WNBA tables come from a DIFFERENT provider than their
                        # fixtures, so their ids can never match and only the name can link
                        # them. Scoped to this sport, and to this league where we have one.
                        Team.league_id == fixture.league_id,
                    ),
                )
            )
        )
        .scalars()
        .all()
    )
    known = {team.external_id: team.id for team in our_teams}
    by_name = {_normalise_club_name(team.name): team.id for team in our_teams}

    def link(row: dict):
        """Id first, name only as a fallback — an id match is exact, a name match is a guess
        that happens to be a very good one here (18 of 18 NBA clubs, measured)."""
        return known.get(row["team_external_id"]) or by_name.get(
            _normalise_club_name(row["team_name"])
        )

    return StandingsResponse(
        league_slug=league.slug,
        league_name=league.name,
        columns=_STANDINGS_COLUMNS.get(sport.slug, []),
        rows=[
            StandingRowResponse(**row, team_id=link(row), values=_standings_values(sport.slug, row))
            for row in rows
        ],
    )


@router.get("/teams/{team_id}/schedule", response_model=TeamScheduleResponse | None)
async def get_team_schedule(team_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """A team's last results and next fixtures, across every competition.

    NOT BUILT FROM OUR OWN FIXTURES TABLE, and that was measured rather than assumed: at the
    time this shipped, ZERO teams in any league had ten completed fixtures stored and EPL's
    median was three, because ingest had been accumulating for about six weeks. The provider
    also returns cup ties and European nights that we never ingest at all — which are exactly
    the rows that make a form run make sense.
    """
    from app.adapters.api_football import fetch_team_schedule

    team = (await db.execute(select(Team).where(Team.id == team_id))).scalar_one_or_none()
    if team is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Team not found")
    sport = (await db.execute(select(Sport).where(Sport.id == team.sport_id))).scalar_one_or_none()
    if sport is None or sport.slug != "football" or not team.external_id:
        return None
    try:
        rows = await fetch_team_schedule(team.external_id)
    except httpx.HTTPError:
        logger.warning("Team schedule fetch failed for %s", team.external_id)
        return None
    return TeamScheduleResponse(
        team_external_id=team.external_id,
        team_name=team.name,
        rows=[TeamFixtureRow(**dataclasses.asdict(row)) for row in rows],
    )


@router.get("/fixtures/{fixture_id}/odds", response_model=list[OddsLineResponse])
async def get_fixture_odds(fixture_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    odds_rows = _newest_odds_per_book(
        (await db.execute(select(Odds).where(Odds.fixture_id == fixture_id))).scalars().all()
    )
    return [OddsLineResponse.model_validate(o, from_attributes=True) for o in odds_rows]


@router.get("/fixtures/{fixture_id}/prediction", response_model=PredictionResponse)
async def get_fixture_prediction(fixture_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    prediction_rows = (
        (await db.execute(select(Prediction).where(Prediction.fixture_id == fixture_id)))
        .scalars()
        .all()
    )
    latest = max(prediction_rows, key=lambda p: p.created_at, default=None)
    if latest is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No prediction available")
    fixture = (
        await db.execute(select(Fixture).where(Fixture.id == fixture_id))
    ).scalar_one_or_none()
    reference = (await bulk_corners_reference(db, [fixture] if fixture else [])).get(fixture_id)
    return PredictionResponse(
        model_version=latest.model_version,
        home_prob=latest.home_prob,
        draw_prob=latest.draw_prob,
        away_prob=latest.away_prob,
        confidence_tier=latest.confidence_tier.value,
        expected_value=latest.expected_value,
        extra_markets=_build_extra_markets(latest, reference),
    )
