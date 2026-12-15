"""
Regular-season Monte Carlo simulation (win totals, bowl eligibility,
conference championship, CFP field, and national championship
probabilities) for the NCAAFB Season tab -- team outcomes only, no
player-prop leaderboard. Pure functions -- no AWS/storage access.

Game outcomes use Elo win probability (library.features.common.
expected_score). CFP field selection needs a rank-like score per team,
which Elo alone can't provide -- callers pass a `score_teams` callable
backed by the real trained national-ranking model.

Conference champion: the title game's winner once it's played; before
that, the best (wins, point_differential) record among its two teams when
they're set, else among the conference's tracked members. No
head-to-head/common-opponent tiebreakers. point_differential is today's
real value, not simulated forward.

CFP bracket: see CFP_FORMATS. Seeded straight from the ranking, the top
seeds with byes, campus sites in the early rounds (better seed hosts),
then neutral sites; fixed, not reseeded (library.serving.
bracket_simulation.seeded_rounds).

Bowl eligibility: 6+ wins. Doesn't implement the FCS-win or waiver
nuances.
"""
import random
from collections.abc import Callable
from dataclasses import dataclass

from library.features.common import DEFAULT_STARTING_RATING, expected_score
from library.features.elo import params_for
from library.serving.bracket_simulation import seeded_rounds

DEFAULT_HOME_ADVANTAGE = params_for("ncaafb").home_advantage
DEFAULT_K_FACTOR = params_for("ncaafb").k_factor

DEFAULT_SIMULATIONS = 1000
BOWL_ELIGIBILITY_WINS = 6
POWER_CONFERENCES = ("ACC", "Big Ten", "Big 12", "SEC")
INDEPENDENTS = "FBS Independents"
NOTRE_DAME = "87"


@dataclass(frozen=True)
class CfpFormat:
    """One season's playoff: `size` teams, the power-conference champions and
    the best team from any other conference guaranteed a place, plus Notre
    Dame when ranked in the top `notre_dame_top` (None: no guarantee)."""

    size: int
    round_names: tuple[str, ...]
    campus_rounds: int
    notre_dame_top: int | None = None

    @property
    def byes(self) -> int:
        return 2 ** len(self.round_names) - self.size

    def home_advantages(self, home_advantage: float) -> list[float]:
        return [home_advantage if i < self.campus_rounds else 0.0 for i in range(len(self.round_names))]


_LATE_ROUNDS = ("Quarterfinals", "Semifinals", "National Championship")
TWELVE_TEAMS = CfpFormat(12, ("First Round", *_LATE_ROUNDS), campus_rounds=1, notre_dame_top=12)
TWENTY_FOUR_TEAMS = CfpFormat(24, ("First Round", "Second Round", *_LATE_ROUNDS), campus_rounds=2)
# {first season: format}; a format lasts until the next entry.
CFP_FORMATS = {2024: TWELVE_TEAMS, 2027: TWENTY_FOUR_TEAMS}
CFP_FIELD_SIZE = TWELVE_TEAMS.size


def cfp_format(season: int | None) -> CfpFormat:
    started = [first for first in CFP_FORMATS if season is not None and first <= season]
    return CFP_FORMATS[max(started, default=min(CFP_FORMATS))]


def _group_by_conference(team_conference: dict[str, str]) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for team_id, conference in team_conference.items():
        if conference:
            result.setdefault(conference, []).append(team_id)
    return result


def _conference_champion(
    members: list[str], wins: dict[str, int], point_differential: dict[str, int], title_game: tuple[str, ...] = (),
) -> str:
    """`title_game` is its winner alone once played, its two teams before."""
    def sort_key(team_id: str) -> tuple[int, int]:
        return (wins.get(team_id, 0), point_differential.get(team_id, 0))

    return max(title_game or members, key=sort_key)


def _select_cfp_field(
    model_scores: dict[str, float], champions: dict[str, str], team_conference: dict[str, str], fmt: CfpFormat = TWELVE_TEAMS,
) -> list[str]:
    """The field's seeds in order (seed 1 first), straight by ranking: the
    best `fmt.size` teams, a guaranteed team outside them taking the lowest
    places. Lower model_scores is better; a missing team sorts last."""
    def score(team_id: str) -> float:
        return model_scores.get(team_id, float("inf"))

    ranked = sorted(set(model_scores) | set(champions.values()), key=score)
    guaranteed = [champions[c] for c in POWER_CONFERENCES if c in champions]
    others = [t for t in ranked if team_conference.get(t) not in (*POWER_CONFERENCES, INDEPENDENTS, None)]
    guaranteed += others[:1]
    if fmt.notre_dame_top is not None and NOTRE_DAME in ranked[: fmt.notre_dame_top]:
        guaranteed.append(NOTRE_DAME)
    at_large = [t for t in ranked if t not in guaranteed][: fmt.size - len(set(guaranteed))]
    return sorted({*guaranteed, *at_large}, key=score)


def _play(team_a: str, team_b: str, ratings: dict[str, float], home_advantage: float, rng: random.Random) -> str:
    rating_a = ratings.get(team_a, DEFAULT_STARTING_RATING)
    rating_b = ratings.get(team_b, DEFAULT_STARTING_RATING)
    probability_a = expected_score(rating_a, rating_b, home_advantage)
    return team_a if rng.random() < probability_a else team_b


def _simulate_cfp_bracket(
    seeds: list[str], ratings: dict[str, float], home_advantage: float, rng: random.Random, fmt: CfpFormat = TWELVE_TEAMS,
) -> str:
    """The national champion of one simulated CFP."""
    def play_round(_name, pairs, advantage):
        winners = [_play(a, b, ratings, advantage, rng) for a, b, _, _ in pairs]
        return None, [(w, seed_a if w == a else seed_b) for w, (a, _, seed_a, seed_b) in zip(winners, pairs)]

    return seeded_rounds(play_round, seeds, list(fmt.round_names), fmt.home_advantages(home_advantage))[1]


def _simulate_regular_season_games(
    remaining_games: list[tuple[str, str]], teams: set[str], wins: dict[str, int], losses: dict[str, int],
    ratings: dict[str, float], home_advantage: float, k_factor: float, rng: random.Random,
) -> None:
    """One simulated regular season's worth of remaining games -- mutates
    wins/losses/ratings in place."""
    for home_id, away_id in remaining_games:
        if home_id not in teams or away_id not in teams:
            continue
        home_rating = ratings.get(home_id, DEFAULT_STARTING_RATING)
        away_rating = ratings.get(away_id, DEFAULT_STARTING_RATING)
        home_win_probability = expected_score(home_rating, away_rating, home_advantage)
        home_won = rng.random() < home_win_probability
        winner_id = home_id if home_won else away_id
        loser_id = away_id if home_won else home_id

        wins[winner_id] += 1
        losses[loser_id] += 1

        actual_home = 1.0 if home_won else 0.0
        ratings[home_id] = home_rating + k_factor * (actual_home - home_win_probability)
        ratings[away_id] = away_rating + k_factor * ((1 - actual_home) - (1 - home_win_probability))


def _simulate_conference_champions(
    conferences: dict[str, list[str]], wins: dict[str, int], point_differential: dict[str, int],
    conference_champion_totals: dict[str, int], title_games: dict[str, tuple[str, ...]],
) -> dict[str, str]:
    """{conference: champion_team_id} for one simulated regular season --
    mutates conference_champion_totals in place."""
    champions = {
        conference: _conference_champion(members, wins, point_differential, title_games.get(conference, ()))
        for conference, members in conferences.items()
    }
    for champion_team in champions.values():
        conference_champion_totals[champion_team] += 1
    return champions


def simulate_season(
    current_wins: dict[str, int],
    current_losses: dict[str, int],
    point_differential: dict[str, int],
    remaining_games: list[tuple[str, str]],
    current_ratings: dict[str, float],
    team_conference: dict[str, str],
    score_teams: Callable[[dict[str, int], dict[str, int], dict[str, float]], dict[str, float]],
    simulations: int = DEFAULT_SIMULATIONS,
    home_advantage: float = DEFAULT_HOME_ADVANTAGE,
    k_factor: float = DEFAULT_K_FACTOR,
    rng: random.Random | None = None,
    fmt: CfpFormat = TWELVE_TEAMS,
    title_games: dict[str, tuple[str, ...]] | None = None,
) -> dict[str, dict]:
    """Runs `simulations` Monte Carlo season paths from today's actual record forward.

    team_conference is {team_id: conference}; the tracked team set is
    derived from its keys. remaining_games must already be filtered to
    FBS-vs-FBS matchups (both sides present in team_conference).

    score_teams is called once per simulated season with that
    iteration's final (wins, losses, ratings) and must return a
    {team_id: score} dict (lower is better) for every tracked team --
    used only to pick the CFP field (`fmt`'s size and places), not game
    outcomes. title_games: see _conference_champion, per conference.
    """
    rng = rng or random.Random()
    teams = set(team_conference)
    conferences = _group_by_conference(team_conference)

    win_totals = dict.fromkeys(teams, 0.0)
    loss_totals = dict.fromkeys(teams, 0.0)
    conference_champion_totals = dict.fromkeys(teams, 0)
    bowl_totals = dict.fromkeys(teams, 0)
    cfp_totals = dict.fromkeys(teams, 0)
    championship_totals = dict.fromkeys(teams, 0)

    for _ in range(simulations):
        wins = {team_id: current_wins.get(team_id, 0) for team_id in teams}
        losses = {team_id: current_losses.get(team_id, 0) for team_id in teams}
        ratings = dict(current_ratings)

        _simulate_regular_season_games(remaining_games, teams, wins, losses, ratings, home_advantage, k_factor, rng)

        for team_id in teams:
            win_totals[team_id] += wins[team_id]
            loss_totals[team_id] += losses[team_id]
            if wins[team_id] >= BOWL_ELIGIBILITY_WINS:
                bowl_totals[team_id] += 1

        champions = _simulate_conference_champions(conferences, wins, point_differential, conference_champion_totals, title_games or {})

        model_scores = score_teams(wins, losses, ratings)
        seeds = _select_cfp_field(model_scores, champions, team_conference, fmt)
        for team_id in seeds:
            cfp_totals[team_id] += 1

        champion = _simulate_cfp_bracket(seeds, ratings, home_advantage, rng, fmt)
        championship_totals[champion] += 1

    return {
        team_id: {
            "projected_wins": win_totals[team_id] / simulations,
            "projected_losses": loss_totals[team_id] / simulations,
            "conference_champion_probability": conference_champion_totals[team_id] / simulations,
            "bowl_probability": bowl_totals[team_id] / simulations,
            "playoff_probability": cfp_totals[team_id] / simulations,
            "championship_probability": championship_totals[team_id] / simulations,
        }
        for team_id in teams
    }
