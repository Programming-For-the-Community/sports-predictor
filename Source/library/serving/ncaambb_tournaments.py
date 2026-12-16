"""
NCAA MBB's real tournament brackets, read from the season's own events:
conference tournaments (conference_tree) and March Madness
(march_madness_field). Both return None until the real bracket is known,
and the caller projects one instead.
"""
import re
from collections.abc import Callable
from dataclasses import dataclass, field

from library.serving.common import _home_and_away

_MARCH_MADNESS_PREFIX = "Men's Basketball Championship - "
_REGION = re.compile(r"(\w+) Region")
_PART = " - "
FIRST_FOUR = "First Four"
ROUND_OF_64 = "1st Round"
FINAL_FOUR = "Final Four"
REGION_SEEDS = 16

_CONFERENCE_FINAL = re.compile(r"^(Final|Championship)\b")
_PLURAL_ROUNDS = {"Quarterfinal": "Quarterfinals", "Semifinal": "Semifinals", "Final": "Championship"}


def march_madness_round(event: dict) -> tuple[str | None, str] | None:
    """(region, round) from an NCAA tournament game's headline, else None:
    "Men's Basketball Championship - East Region - Elite 8" is ("East",
    "Elite 8"); a headline with no region is (None, round)."""
    note = event.get("tournament_note") or ""
    at = note.find(_MARCH_MADNESS_PREFIX)
    if at < 0:
        return None
    rest = note[at + len(_MARCH_MADNESS_PREFIX):]
    first, after = _split_part(rest)
    region = _REGION.fullmatch(first)
    if region and after:
        return region.group(1), _split_part(after)[0]
    return (None, first) if first else None


def _split_part(text: str) -> tuple[str, str | None]:
    """(text up to the first " - " after its first character, the rest);
    the rest is None when there is no such " - "."""
    at = text.find(_PART, 1)
    if at < 0:
        return text, None
    return text[:at], text[at + len(_PART):]


def _conference_round(note: str) -> str | None:
    """The round from a conference tournament headline: "Big Ten - Semifinal" is "Semifinal"."""
    first, rest = _split_part(note)
    if not first or not rest:
        return None
    return _split_part(rest)[0]


@dataclass
class MarchMadnessField:
    """regions[name][seed]: the one team in that place, or the two teams in
    its First Four game. region_order pairs the Final Four: [0] meets [1]
    and [2] meets [3]."""

    regions: dict[str, dict[int, tuple[str, ...]]]
    region_order: list[str]


def _seeded_sides(event: dict) -> list[tuple[str, int | None]]:
    home_away = _home_and_away(event)
    if home_away is None:
        return []
    return list(zip(home_away, (event.get("home_seed"), event.get("away_seed"))))


def _region_order(events: list[dict], regions: dict, known_pairs: list[tuple[str, str]], default: list[str]) -> list[str]:
    """The Final Four's pairs of regions: from a real Final Four game, else
    `known_pairs`, else `default`'s own order."""
    region_of = {team: name for name, seeds in regions.items() for teams in seeds.values() for team in teams}
    pairs = list(known_pairs)
    for event in events:
        parsed, sides = march_madness_round(event), _home_and_away(event)
        if parsed is not None and parsed[1] == FINAL_FOUR and sides is not None and all(t in region_of for t in sides):
            pairs = [tuple(region_of[team] for team in sides)]
            break
    if not pairs:
        return default
    first = sorted(pairs[0])
    return [*first, *(name for name in default if name not in first)]


def march_madness_field(
    events: list[dict], region_names: list[str], known_pairs: list[tuple[str, str]], is_team: Callable[[str], bool],
) -> MarchMadnessField | None:
    """The real 68-team field once all four regions' sixteen places are set."""
    regions: dict[str, dict[int, tuple[str, ...]]] = {name: {} for name in region_names}
    for wanted in (ROUND_OF_64, FIRST_FOUR):  # a First Four pair replaces its winner's own place
        for event in events:
            parsed = march_madness_round(event)
            if parsed is None or parsed[1] != wanted or parsed[0] not in regions:
                continue
            sides = [(team, seed) for team, seed in _seeded_sides(event) if seed is not None and is_team(team)]
            if wanted == FIRST_FOUR and len(sides) == 2:
                regions[parsed[0]][int(sides[0][1])] = (sides[0][0], sides[1][0])
            elif wanted == ROUND_OF_64:
                regions[parsed[0]].update({int(seed): (team,) for team, seed in sides})
    if any(set(seeds) != set(range(1, REGION_SEEDS + 1)) for seeds in regions.values()):
        return None
    return MarchMadnessField(regions, _region_order(events, regions, known_pairs, region_names))


@dataclass(eq=False)
class _Game:
    round_index: int
    sides: list  # each a team id, or the _Game whose winner plays here


@dataclass
class ConferenceTree:
    round_names: list[str]
    rounds: list[list[_Game]] = field(default_factory=list)

    def play(self, play_round, seeds: dict[str, int], home_advantage: float) -> tuple[list[dict], str]:
        """(rounds, champion), home advantage in the first round only."""
        winners: dict[int, str] = {}
        payloads = []
        for index, (name, games) in enumerate(zip(self.round_names, self.rounds)):
            pairs = []
            for game in games:
                a, b = sorted(
                    (winners[id(side)] if isinstance(side, _Game) else side for side in game.sides), key=seeds.__getitem__,
                )
                pairs.append((a, b, seeds[a], seeds[b]))
            payload, advancing = play_round(name, pairs, 0.0 if index else home_advantage)
            payloads.append(payload)
            winners.update((id(game), winner) for game, (winner, _) in zip(games, advancing))
        return payloads, winners[id(self.rounds[-1][0])]


def _rounds_in_order(events: list[dict]) -> list[tuple[str, list[dict]]]:
    rounds: dict[str, list[dict]] = {}
    for event in events:
        round_name = _conference_round(event.get("tournament_note") or "")
        if round_name:
            rounds.setdefault(round_name, []).append(event)

    def first_tip(label: str) -> str:
        return min(e.get("kickoff_time") or e.get("event_date") or "" for e in rounds[label])

    return [(label, rounds[label]) for label in sorted(rounds, key=first_tip)]


class _NoBracket(Exception):
    """The games on file don't add up to one bracket."""


# One side still in the tournament: its best seed, its bracket node (a team
# or a _Game), and every team that could come out of it.
_Entry = tuple[float, object, frozenset]


def _round_entries(
    alive: list[_Entry], known: list[tuple[str, ...]], later: set[str], slots: int,
) -> tuple[list[_Entry], list[_Entry], list[str], int]:
    """(playing, sitting out, joining teams, further joins needed) for one
    round of `slots` places: sides in its real games first, then the other
    sides left, the worst seeds if there are too many, then new teams. A side
    with a real game in a `later` round and none here sits out."""
    here = {team for game in known for team in game}
    playing = [e for e in alive if e[2] & here]
    joining = [t for t in sorted(here) if not any(t in e[2] for e in playing)]
    free = sorted((e for e in alive if not e[2] & (here | later)), key=lambda e: e[0])
    room = slots - len(playing) - len(joining)
    if room < 0:
        raise _NoBracket
    filler = free[max(0, len(free) - room):] if room else []
    playing += filler
    chosen = {id(e) for e in playing}
    return playing, [e for e in alive if id(e) not in chosen], joining, slots - len(playing) - len(joining)


def _walk(rounds: list[list[tuple[str, ...]]], rank: dict[str, int], joins: list[list[str]] | None) -> tuple[list[_Entry], list[int]]:
    """Plays the rounds' shape through. (sides left at the end, further joins
    each round needs) -- with `joins` the teams filling them, else blanks."""
    alive: list[_Entry] = []
    needed = []
    for index, games in enumerate(rounds):
        later = {team for other in rounds[index + 1:] for game in other for team in game}
        playing, resting, joining, missing = _round_entries(alive, games, later, 2 * len(games))
        new = joining + (joins[index] if joins else [None] * missing)
        playing += [(rank.get(t, len(rank)), t, frozenset(() if t is None else (t,))) for t in new]
        needed.append(missing)
        alive = resting + [
            (min(a[0], b[0]), _Game(index, [side[1] for side in sorted((a, b), key=lambda e: e[0])]), a[2] | b[2])
            for a, b in _pair_up(playing, [g for g in games if len(g) == 2])
        ]
    return alive, needed


def _fill_joins(rounds: list[list[tuple[str, ...]]], needed: list[int], seed_order: list[str]) -> list[list[str]]:
    """The teams not in any game yet, the best seeds joining in the latest rounds."""
    seen = {team for games in rounds for game in games for team in game}
    spare = [team for team in seed_order if team not in seen]
    joins: list[list[str]] = [[] for _ in rounds]
    for index in reversed(range(len(rounds))):
        if needed[index] > len(spare):
            raise _NoBracket
        joins[index], spare = spare[:needed[index]], spare[needed[index]:]
    return joins


def _pair_up(entries: list[_Entry], known: list[tuple[str, ...]]) -> list[tuple[_Entry, _Entry]]:
    """Real meetings first, then the best entry left against the worst left."""
    pairs, left = [], sorted(entries, key=lambda entry: entry[0])
    for team_a, team_b in known:
        a = next((e for e in left if team_a in e[2]), None)
        b = next((e for e in left if team_b in e[2]), None)
        if a is not None and b is not None and a is not b:
            pairs.append((a, b))
            left = [e for e in left if e is not a and e is not b]
    while len(left) > 1:
        pairs.append((left.pop(0), left.pop()))
    return pairs


def _in_bracket_order(final: _Game, rounds: int) -> list[list[_Game]]:
    ordered: list[list[_Game]] = [[] for _ in range(rounds)]

    def visit(game) -> None:
        if isinstance(game, _Game):
            ordered[game.round_index].append(game)
            for side in game.sides:
                visit(side)

    visit(final)
    return ordered


def conference_tree(events: list[dict], seed_order: list[str]) -> ConferenceTree | None:
    """A conference tournament's bracket from its scheduled and played games:
    each round's real number of games (so its real byes), its real meetings
    where known, seeds paired best against worst elsewhere. None until every
    round up to the final is on the schedule."""
    labelled = _rounds_in_order(events)
    if not labelled or not _CONFERENCE_FINAL.match(labelled[-1][0]) or len(labelled[-1][1]) != 1:
        return None
    rank = {team: i for i, team in enumerate(seed_order)}
    games = [
        [tuple(t for t in (_home_and_away(e) or ()) if t in rank) for e in round_events] for _, round_events in labelled
    ]
    try:
        _, needed = _walk(games, rank, None)
        alive, _ = _walk(games, rank, _fill_joins(games, needed, seed_order))
    except _NoBracket:
        return None
    if len(alive) != 1:
        return None
    names = [_PLURAL_ROUNDS.get(label, label) for label, _ in labelled]
    return ConferenceTree(names, _in_bracket_order(alive[0][1], len(names)))
