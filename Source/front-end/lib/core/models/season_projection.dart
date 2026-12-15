import 'upset.dart';

/// Mirrors GET /{sport}/season's response shape.
class TeamStanding {
  const TeamStanding({
    required this.teamId,
    required this.division,
    required this.wins,
    required this.losses,
    required this.ties,
    required this.projectedWins,
    required this.projectedLosses,
    required this.divisionWinnerProbability,
    required this.playoffProbability,
    required this.championshipProbability,
    this.playInProbability,
    this.name,
    this.abbreviation,
    this.currentRank,
    this.modelRank,
    this.color,
  });

  final String teamId;
  // Off the team entity; null for an unseeded entity.
  final String? name;
  final String? abbreviation;
  final String? color;
  // NCAAFB/NCAA MBB only -- the real current national ranking (CFBD's
  // weekly rankings for NCAAFB, the AP Top 25 poll for NCAA MBB), 1-based.
  // Null for NFL/NBA and for an unranked team.
  final int? currentRank;
  // NCAAFB/NCAA MBB only -- the national-ranking model's own opinion of
  // today's ranking, shown alongside currentRank for comparison. Null for
  // NFL/NBA and for NCAAFB/NCAA MBB before the ranking model is promoted.
  final int? modelRank;
  // "AFC East"/"NFC West"/etc for NFL, or the team's conference for every
  // other sport (NCAAFB has no division concept). Used to group standings
  // (see season_page.dart's _groupByDivision).
  final String? division;
  final int wins;
  final int losses;
  final int ties;
  // Monte Carlo season-end projection -- no projectedTies; the simulation
  // never draws a tie.
  final double projectedWins;
  final double projectedLosses;
  final double divisionWinnerProbability;
  final double playoffProbability;
  final double championshipProbability;
  // NBA only -- fraction of simulated paths where this team finishes
  // seeds 7-10 and plays at least one play-in game. Null for every other
  // sport.
  final double? playInProbability;

  // Simulation-derived fields default rather than require -- a standings
  // row is missing them during routine early-season states (simulation
  // skipped until enough teams are tracked or a model is promoted), not a
  // parse failure.
  //
  // division_winner_probability (NFL), conference_champion_probability
  // (NCAAFB), and conference_tournament_champion_probability (NCAA MBB)
  // are the same "won their group" concept at each sport's own
  // granularity, so divisionWinnerProbability reads whichever key its
  // sport's backend sends. Same pattern for playoffProbability
  // (ncaa_tournament_probability -- "made the elimination field") and
  // championshipProbability (national_champion_probability). NCAA MBB's
  // round-by-round probabilities (first_four/round_of_64/sweet_16/
  // elite_eight/final_four/championship_game) aren't surfaced here --
  // the March Madness bracket tab shows that progression directly.
  factory TeamStanding.fromJson(Map<String, dynamic> json) => TeamStanding(
        teamId: json['team_id'] as String,
        division: json['division'] as String? ?? json['conference'] as String?,
        wins: json['wins'] as int,
        losses: json['losses'] as int,
        ties: json['ties'] as int? ?? 0,
        projectedWins: (json['projected_wins'] as num?)?.toDouble() ?? (json['wins'] as int).toDouble(),
        projectedLosses: (json['projected_losses'] as num?)?.toDouble() ?? 0.0,
        divisionWinnerProbability: _divisionWinnerProbability(json),
        playoffProbability: _playoffProbability(json),
        championshipProbability: _championshipProbability(json),
        playInProbability: (json['play_in_probability'] as num?)?.toDouble(),
        name: json['name'] as String?,
        abbreviation: json['abbreviation'] as String?,
        currentRank: json['current_rank'] as int?,
        modelRank: json['model_rank'] as int?,
        color: json['color'] as String?,
      );
}

// division_winner_probability (NFL), conference_champion_probability
// (NCAAFB), and conference_tournament_champion_probability (NCAA MBB) are
// the same "won their group" concept at each sport's own granularity --
// see TeamStanding.fromJson's own doc comment.
double _divisionWinnerProbability(Map<String, dynamic> json) =>
    (json['division_winner_probability'] as num? ??
            json['conference_champion_probability'] as num? ??
            json['conference_tournament_champion_probability'] as num?)
        ?.toDouble() ??
    0.0;

double _playoffProbability(Map<String, dynamic> json) =>
    (json['playoff_probability'] as num? ?? json['ncaa_tournament_probability'] as num?)?.toDouble() ?? 0.0;

double _championshipProbability(Map<String, dynamic> json) =>
    (json['championship_probability'] as num? ?? json['national_champion_probability'] as num?)?.toDouble() ?? 0.0;

/// One row in a player-prop leaderboard -- `name` falls back to
/// `entityId` the same way PlayerStatLine does.
class LeaderboardEntry {
  const LeaderboardEntry({
    required this.entityId,
    required this.name,
    required this.currentTotal,
    required this.projectedTotal,
  });

  final String entityId;
  final String? name;
  final double currentTotal;
  final double projectedTotal;

  String get displayName => name ?? entityId;

  factory LeaderboardEntry.fromJson(Map<String, dynamic> json) => LeaderboardEntry(
        entityId: json['entity_id'] as String,
        name: json['name'] as String?,
        currentTotal: (json['current_total'] as num).toDouble(),
        projectedTotal: (json['projected_total'] as num).toDouble(),
      );
}

/// One row in an NBA Cup group's standings. `group` itself isn't carried
/// on this row -- it's already the key of the map it lives in (see
/// CupProjection.groups).
class CupTeamStanding {
  const CupTeamStanding({
    required this.teamId,
    required this.groupWins,
    required this.groupLosses,
    required this.groupWinnerProbability,
    required this.knockoutProbability,
    required this.cupFinalistProbability,
    required this.championProbability,
    this.name,
    this.abbreviation,
    this.color,
  });

  final String teamId;
  final String? name;
  final String? abbreviation;
  final String? color;
  // Actual, this-Cup-so-far group-play record (not the team's overall
  // season record).
  final int groupWins;
  final int groupLosses;
  final double groupWinnerProbability;
  final double knockoutProbability;
  final double cupFinalistProbability;
  final double championProbability;

  String get displayName => abbreviation ?? name ?? teamId;

  factory CupTeamStanding.fromJson(Map<String, dynamic> json) => CupTeamStanding(
        teamId: json['team_id'] as String,
        name: json['name'] as String?,
        abbreviation: json['abbreviation'] as String?,
        color: json['color'] as String?,
        groupWins: json['group_wins'] as int? ?? 0,
        groupLosses: json['group_losses'] as int? ?? 0,
        groupWinnerProbability: (json['group_winner_probability'] as num?)?.toDouble() ?? 0.0,
        knockoutProbability: (json['knockout_probability'] as num?)?.toDouble() ?? 0.0,
        cupFinalistProbability: (json['cup_finalist_probability'] as num?)?.toDouble() ?? 0.0,
        championProbability: (json['champion_probability'] as num?)?.toDouble() ?? 0.0,
      );
}

/// NBA Cup (in-season tournament) projection, separate from the
/// end-of-year playoff odds on TeamStanding. NBA only; every other sport's
/// `cup` is null. Also null for NBA whenever the current season's group
/// assignments aren't in CUP_GROUPS yet.
class CupProjection {
  const CupProjection({required this.groups});

  /// "Eastern A"/"Western C"/etc -> that group's teams, sorted
  /// server-side by group_wins descending.
  final Map<String, List<CupTeamStanding>> groups;

  factory CupProjection.fromJson(Map<String, dynamic> json) => CupProjection(
        groups: (json['groups'] as Map<String, dynamic>).map(
          (group, teams) => MapEntry(
            group,
            (teams as List<dynamic>).map((t) => CupTeamStanding.fromJson(t as Map<String, dynamic>)).toList(),
          ),
        ),
      );
}

/// BracketMatchup.status' 3 possible values -- season_page.dart's own
/// _statusLabel/_statusColor switch on these instead of retyping the raw
/// strings. h2h-only (NFL/NBA/NCAAFB/NCAA MBB bracket pages); PGA/F1 have
/// no bracket page and no analog for this vocabulary.
abstract final class BracketMatchupStatus {
  static const projected = 'projected';
  static const scheduled = 'scheduled';
  static const finalStatus = 'final'; // `final` is a reserved word
}

/// One resolved bracket slot -- a 3-state design: "projected" (no real
/// game exists yet -- the model's own deterministic pick), "scheduled" (a
/// real game exists, not yet played), or "final" (a real game exists and
/// is completed). seedA/seedB are null on a cross-conference matchup (the
/// Super Bowl/NBA Finals/Cup Championship) since the two sides' seeds
/// aren't on one shared scale.
class BracketMatchup {
  const BracketMatchup({
    required this.teamA,
    required this.teamB,
    required this.status,
    this.seedA,
    this.seedB,
    this.predictedWinner,
    this.winProbability,
    this.actualWinner,
    this.actualHomeScore,
    this.actualAwayScore,
    this.winsA,
    this.winsB,
    this.predictedWinsA,
    this.predictedWinsB,
    this.chanceA,
    this.chanceB,
    this.seriesWinsA,
    this.seriesWinsB,
    this.flag,
  });

  // Null on the side that got a bye into this round -- see
  // season_simulation.py's own project_single_elim_bracket docstring
  // (conference tournaments and March Madness regions have field sizes
  // that aren't always a power of two).
  final String? teamA;
  final String? teamB;
  final int? seedA;
  final int? seedB;
  final String status;

  /// Null when a real, scheduled game exists but no prediction has been
  /// computed for it yet.
  final String? predictedWinner;
  final double? winProbability;

  /// Only present when status == "final".
  final String? actualWinner;
  final int? actualHomeScore;
  final int? actualAwayScore;

  /// NBA best-of-7 series record (teamA's/teamB's win count so far this
  /// series). Null for a sport/round with no series concept (NFL/NCAAFB,
  /// and NBA's own Play-In round); present (0/0 at minimum) for every
  /// other NBA playoff round.
  final int? winsA;
  final int? winsB;

  /// The single most likely final record the series ends at, distinct
  /// from winsA/winsB's current/live record. Null once "final" or for a
  /// non-series matchup.
  final int? predictedWinsA;
  final int? predictedWinsB;

  /// Each side's chance to win this game or series from where it stands
  /// now. Null in payloads from before the simulated bracket.
  final double? chanceA;
  final double? chanceB;

  /// The series record as the shown simulated run ends it (the real record
  /// once final).
  final int? seriesWinsA;
  final int? seriesWinsB;

  /// UPSET or UPSET WATCH, judged against the betting (else seed) favourite.
  final UpsetFlag? flag;

  bool get isFinal => status == BracketMatchupStatus.finalStatus;

  /// True for a real best-of-7 series slot -- lets the UI show a running
  /// series record instead of a single game's score.
  bool get isSeries => winsA != null && winsB != null;

  factory BracketMatchup.fromJson(Map<String, dynamic> json) => BracketMatchup(
        teamA: json['team_a'] as String?,
        teamB: json['team_b'] as String?,
        status: json['status'] as String? ?? BracketMatchupStatus.projected,
        seedA: json['seed_a'] as int?,
        seedB: json['seed_b'] as int?,
        predictedWinner: json['predicted_winner'] as String?,
        winProbability: (json['win_probability'] as num?)?.toDouble(),
        actualWinner: json['actual_winner'] as String?,
        actualHomeScore: json['actual_home_score'] as int?,
        actualAwayScore: json['actual_away_score'] as int?,
        winsA: json['wins_a'] as int?,
        winsB: json['wins_b'] as int?,
        predictedWinsA: json['predicted_wins_a'] as int?,
        predictedWinsB: json['predicted_wins_b'] as int?,
        chanceA: (json['chance_a'] as num?)?.toDouble(),
        chanceB: (json['chance_b'] as num?)?.toDouble(),
        seriesWinsA: json['series_wins_a'] as int?,
        seriesWinsB: json['series_wins_b'] as int?,
        flag: switch (json['flag']) {
          'upset' => UpsetFlag.upset,
          'watch' => UpsetFlag.watch,
          _ => null,
        },
      );
}

class BracketRound {
  const BracketRound({required this.round, required this.matchups});

  final String round;
  final List<BracketMatchup> matchups;

  factory BracketRound.fromJson(Map<String, dynamic> json) => BracketRound(
        round: json['round'] as String,
        matchups: (json['matchups'] as List<dynamic>)
            .map((m) => BracketMatchup.fromJson(m as Map<String, dynamic>))
            .toList(),
      );
}

/// A team's display name/abbreviation for a bracket, keyed by id in one
/// lookup map instead of carried on every row (a bracket team id appears
/// in several matchups).
class BracketTeamName {
  const BracketTeamName({this.name, this.abbreviation, this.color});

  final String? name;
  final String? abbreviation;
  final String? color;

  factory BracketTeamName.fromJson(Map<String, dynamic> json) => BracketTeamName(
        name: json['name'] as String?,
        abbreviation: json['abbreviation'] as String?,
        color: json['color'] as String?,
      );
}

/// One team's row in [RoundOdds]: its chance of reaching each column's
/// round, the last column being the title.
class RoundOddsRow {
  const RoundOddsRow({required this.teamId, required this.values, this.seed});

  final String teamId;
  final int? seed;
  final List<double> values;

  factory RoundOddsRow.fromJson(Map<String, dynamic> json) => RoundOddsRow(
        teamId: json['team_id'] as String,
        seed: json['seed'] as int?,
        values: [for (final value in json['values'] as List<dynamic>) (value as num).toDouble()],
      );
}

/// How often each team reached each round across every simulated run,
/// grouped by conference or region (already in seed order).
class RoundOdds {
  const RoundOdds({required this.columns, required this.groups, this.simulations});

  final List<String> columns;
  final Map<String, List<RoundOddsRow>> groups;
  final int? simulations;

  /// Null for a payload from before the simulated bracket.
  static RoundOdds? fromBracketJson(Map<String, dynamic> json) {
    final odds = json['round_odds'] as Map<String, dynamic>?;
    if (odds == null) return null;
    return RoundOdds(
      columns: [for (final column in odds['columns'] as List<dynamic>) column as String],
      groups: (odds['groups'] as Map<String, dynamic>).map(
        (group, rows) => MapEntry(group, [for (final row in rows as List<dynamic>) RoundOddsRow.fromJson(row as Map<String, dynamic>)]),
      ),
      simulations: json['simulations'] as int?,
    );
  }
}

/// A full bracket -- either conference-split (NFL/NBA: two conferences'
/// own round lists plus one cross-conference final matchup) or flat
/// (NCAAFB: one unified bracket, its championship already the last round
/// in `rounds`). Exactly one of `conferences`/`rounds` is populated for
/// any given sport.
class BracketProjection {
  const BracketProjection({
    required this.conferences,
    required this.rounds,
    required this.teamNames,
    this.finalMatchup,
    this.champion,
    this.roundOdds,
  });

  /// Conference name -> that conference's own round list. Empty for a
  /// flat-bracket sport (NCAAFB).
  final Map<String, List<BracketRound>> conferences;

  /// NCAAFB's own flat round list. Null for a conference-split sport.
  final List<BracketRound>? rounds;

  /// The Super Bowl (NFL) / Finals (NBA) / Cup Championship (NBA Cup) --
  /// null for a flat-bracket sport, where the championship is just the
  /// last entry in `rounds` instead.
  final BracketMatchup? finalMatchup;

  final String? champion;

  /// team_id -> display name/abbreviation. A team id missing here falls
  /// back to the raw id, same as teamDisplayFor's own convention.
  final Map<String, BracketTeamName> teamNames;

  final RoundOdds? roundOdds;

  factory BracketProjection.fromJson(Map<String, dynamic> json) {
    final conferencesJson = json['conferences'] as Map<String, dynamic>?;
    final roundsJson = json['rounds'] as List<dynamic>?;
    // Different sports name their own cross-conference matchup
    // differently (super_bowl/finals/championship).
    final finalMatchupJson = (json['super_bowl'] ?? json['finals'] ?? json['championship']) as Map<String, dynamic>?;
    final teamNamesJson = json['team_names'] as Map<String, dynamic>?;
    return BracketProjection(
      conferences: (conferencesJson ?? {}).map(
        (conference, rounds) => MapEntry(
          conference,
          (rounds as List<dynamic>).map((r) => BracketRound.fromJson(r as Map<String, dynamic>)).toList(),
        ),
      ),
      rounds: roundsJson?.map((r) => BracketRound.fromJson(r as Map<String, dynamic>)).toList(),
      finalMatchup: finalMatchupJson != null ? BracketMatchup.fromJson(finalMatchupJson) : null,
      champion: json['champion'] as String?,
      teamNames: (teamNamesJson ?? {}).map(
        (teamId, info) => MapEntry(teamId, BracketTeamName.fromJson(info as Map<String, dynamic>)),
      ),
      roundOdds: RoundOdds.fromBracketJson(json),
    );
  }
}

/// One March Madness region's own single-elimination bracket (Round of 64
/// through Elite Eight -- the region's own champion advances to the Final
/// Four). NCAA MBB only.
class RegionBracket {
  const RegionBracket({required this.rounds, this.champion});

  final List<BracketRound> rounds;
  final String? champion;

  factory RegionBracket.fromJson(Map<String, dynamic> json) => RegionBracket(
        rounds: (json['rounds'] as List<dynamic>).map((r) => BracketRound.fromJson(r as Map<String, dynamic>)).toList(),
        champion: json['champion'] as String?,
      );
}

/// The full March Madness bracket, region-shaped like the real tournament
/// (First Four trims the field, 4 regions each play down to their own
/// champion, the 4 region champions meet at the Final Four, then the
/// Championship) instead of BracketProjection's single flat round list --
/// NCAA MBB only.
class MarchMadnessBracket {
  const MarchMadnessBracket({
    required this.firstFour,
    required this.regions,
    required this.finalFour,
    required this.teamNames,
    this.championship,
    this.champion,
    this.roundOdds,
    this.regionOrder = const [],
  });

  final List<BracketMatchup> firstFour;

  /// Region name -> that region's own bracket. Always 4 entries in
  /// practice, keyed by the tournament's own traditional 4-name set (see
  /// season_simulation.py's own REGION_NAMES) -- which specific teams
  /// land in which named region isn't real committee data (unknown before
  /// Selection Sunday), but the 4 names themselves are fixed.
  final Map<String, RegionBracket> regions;

  /// The regions in Final Four order: the first two meet, and the last two.
  /// Empty when the payload doesn't say.
  final List<String> regionOrder;

  /// The 2 Final Four matchups (region champion vs region champion).
  final List<BracketMatchup> finalFour;

  final BracketMatchup? championship;
  final String? champion;
  final Map<String, BracketTeamName> teamNames;
  final RoundOdds? roundOdds;

  factory MarchMadnessBracket.fromJson(Map<String, dynamic> json) => MarchMadnessBracket(
        firstFour: (json['first_four'] as List<dynamic>? ?? [])
            .map((m) => BracketMatchup.fromJson(m as Map<String, dynamic>))
            .toList(),
        regions: (json['regions'] as Map<String, dynamic>? ?? {})
            .map((name, r) => MapEntry(name, RegionBracket.fromJson(r as Map<String, dynamic>))),
        finalFour: (json['final_four'] as List<dynamic>? ?? [])
            .map((m) => BracketMatchup.fromJson(m as Map<String, dynamic>))
            .toList(),
        championship:
            json['championship'] != null ? BracketMatchup.fromJson(json['championship'] as Map<String, dynamic>) : null,
        champion: json['champion'] as String?,
        teamNames: (json['team_names'] as Map<String, dynamic>? ?? {})
            .map((teamId, info) => MapEntry(teamId, BracketTeamName.fromJson(info as Map<String, dynamic>))),
        roundOdds: RoundOdds.fromBracketJson(json),
        regionOrder: (json['region_order'] as List<dynamic>? ?? []).cast<String>(),
      );
}

/// One conference tournament's own bracket. NCAA MBB only -- one entry per
/// conference with at least 2 tracked members.
class ConferenceBracket {
  const ConferenceBracket({required this.conference, required this.bracket});

  final String conference;
  final BracketProjection bracket;

  factory ConferenceBracket.fromJson(Map<String, dynamic> json) => ConferenceBracket(
        conference: json['conference'] as String,
        bracket: BracketProjection.fromJson(json['bracket'] as Map<String, dynamic>),
      );
}

class SeasonProjection {
  const SeasonProjection({
    required this.sport,
    required this.season,
    required this.standings,
    required this.leaderboards,
    this.cup,
    this.bracket,
    this.cupBracket,
    this.marchMadnessBracket,
    this.conferenceBrackets,
  });

  final String sport;
  final int? season;

  /// Already sorted by projected_wins descending server-side.
  final List<TeamStanding> standings;

  /// Keyed by TARGET_STAT (e.g. "passing_yards"). Null if the backend
  /// couldn't compute leaderboards.
  final Map<String, List<LeaderboardEntry>>? leaderboards;

  /// NBA only -- see CupProjection's own doc comment for the null cases.
  final CupProjection? cup;

  /// The playoff bracket -- NFL/NCAAFB/NBA only. Null when the sport has
  /// no elimination-bracket concept, or best-effort when unavailable.
  final BracketProjection? bracket;

  /// NBA only -- the separate NBA Cup knockout bracket (distinct from
  /// `cup`'s own group-stage standings). Null for every other sport, and
  /// for NBA before this season's Cup groups are in CUP_GROUPS. Projected
  /// only -- no real-vs-actual reconciliation, unlike `bracket`.
  final BracketProjection? cupBracket;

  /// NCAA MBB only -- the 68-team March Madness bracket, region-shaped
  /// (see MarchMadnessBracket's own doc comment). Null for every other
  /// sport, and for NCAA MBB before conference-tournament champions/
  /// at-large seeding can be resolved.
  final MarchMadnessBracket? marchMadnessBracket;

  /// NCAA MBB only -- one bracket per conference tournament. Null for
  /// every other sport.
  final List<ConferenceBracket>? conferenceBrackets;

  factory SeasonProjection.fromJson(Map<String, dynamic> json) => SeasonProjection(
        sport: json['sport'] as String,
        season: json['season'] as int?,
        standings: (json['standings'] as List<dynamic>? ?? [])
            .map((s) => TeamStanding.fromJson(s as Map<String, dynamic>))
            .toList(),
        leaderboards: json['leaderboards'] != null
            ? (json['leaderboards'] as Map<String, dynamic>).map(
                (stat, entries) => MapEntry(
                  stat,
                  (entries as List<dynamic>)
                      .map((e) => LeaderboardEntry.fromJson(e as Map<String, dynamic>))
                      .toList(),
                ),
              )
            : null,
        cup: json['cup'] != null ? CupProjection.fromJson(json['cup'] as Map<String, dynamic>) : null,
        bracket: json['bracket'] != null ? BracketProjection.fromJson(json['bracket'] as Map<String, dynamic>) : null,
        cupBracket: json['cup_bracket'] != null
            ? BracketProjection.fromJson(json['cup_bracket'] as Map<String, dynamic>)
            : null,
        marchMadnessBracket: json['march_madness_bracket'] != null
            ? MarchMadnessBracket.fromJson(json['march_madness_bracket'] as Map<String, dynamic>)
            : null,
        conferenceBrackets: (json['conference_brackets'] as List<dynamic>?)
            ?.map((c) => ConferenceBracket.fromJson(c as Map<String, dynamic>))
            .toList(),
      );
}
