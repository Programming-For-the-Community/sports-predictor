import 'event_leaders.dart';
import 'event_status.dart';
import 'prediction.dart';

/// Mirrors GET /{sport}/events' response shape.
class ParticipantResult {
  const ParticipantResult({required this.score, required this.won});

  // Both nullable -- `result` can be non-null for a not-yet-played event
  // (e.g. NCAAFB) with these two fields still null inside it, so a null
  // check on `result` alone doesn't mean "the game finished".
  final double? score;
  final bool? won;

  factory ParticipantResult.fromJson(Map<String, dynamic> json) => ParticipantResult(
        score: (json['score'] as num?)?.toDouble(),
        won: json['won'] as bool?,
      );
}

class Participant {
  const Participant({
    required this.entityId, required this.role, required this.result,
    this.name, this.abbreviation, this.conference, this.color,
  });

  final String entityId;
  final String role; // 'home' or 'away'
  final ParticipantResult? result; // null until the event is completed
  // Full team/school name off the team entity.
  final String? name;
  // Off the participant's own team entity -- null on an entity that's
  // never been seeded. NFL prefers its own static/nfl_team_colors.dart
  // table (real brand colors); every other sport uses this as its only
  // source. See teamDisplay's own doc comment.
  final String? abbreviation;
  // Also off the team entity -- null for NFL (no conference field on its
  // team entities). Used to group event_list_page.dart's list when
  // present.
  final String? conference;
  // Bare 6-digit hex, no "#" -- teamDisplayFor/_parseApiColor
  // (nfl_team_colors.dart) parse it. Null for NFL and for any entity
  // never seeded.
  final String? color;

  factory Participant.fromJson(Map<String, dynamic> json) => Participant(
        entityId: json['entity_id'] as String,
        role: json['role'] as String,
        result: json['result'] != null ? ParticipantResult.fromJson(json['result'] as Map<String, dynamic>) : null,
        name: json['name'] as String?,
        abbreviation: json['abbreviation'] as String?,
        conference: json['conference'] as String?,
        color: json['color'] as String?,
      );
}

/// Only present on a completed event. Null means no prediction was ever
/// logged for this event before it was played, not that the backend
/// failed to compute one.
class PredictionComparison {
  const PredictionComparison({
    required this.predictedHomeWinProbability,
    required this.predictedHomeWon,
    required this.actualHomeWon,
    required this.correct,
    required this.predictedMargin,
    required this.actualMargin,
    required this.predictedHomeScore,
    required this.predictedAwayScore,
    required this.actualHomeScore,
    required this.actualAwayScore,
  });

  final double predictedHomeWinProbability;
  final bool predictedHomeWon;
  final bool actualHomeWon;
  final bool correct;
  final double? predictedMargin;
  final double actualMargin;
  final double? predictedHomeScore;
  final double? predictedAwayScore;
  final double actualHomeScore;
  final double actualAwayScore;

  factory PredictionComparison.fromJson(Map<String, dynamic> json) => PredictionComparison(
        predictedHomeWinProbability: (json['predicted_home_win_probability'] as num).toDouble(),
        predictedHomeWon: json['predicted_home_won'] as bool,
        actualHomeWon: json['actual_home_won'] as bool,
        correct: json['correct'] as bool,
        predictedMargin: (json['predicted_margin'] as num?)?.toDouble(),
        actualMargin: (json['actual_margin'] as num).toDouble(),
        predictedHomeScore: (json['predicted_home_score'] as num?)?.toDouble(),
        predictedAwayScore: (json['predicted_away_score'] as num?)?.toDouble(),
        actualHomeScore: (json['actual_home_score'] as num).toDouble(),
        actualAwayScore: (json['actual_away_score'] as num).toDouble(),
      );
}

/// A side's starting goalie (NHL). `tag` is how sure the listing is:
/// ESPN's "Confirmed"/"Expected" on an event, or the prediction's own
/// "Confirmed"/"Probable"/"Predicted".
class EventGoalie {
  const EventGoalie({required this.entityId, required this.name, required this.tag});

  final String entityId;
  final String? name;
  final String? tag;

  String get displayName => name ?? entityId;

  /// {"home": {...}, "away": {...}} keyed by role; `tagKey` names the field
  /// carrying the tag ("status" on an event, "source" on a prediction).
  static Map<String, EventGoalie> mapFromJson(Object? json, String tagKey) {
    if (json is! Map<String, dynamic>) return const {};
    final goalies = <String, EventGoalie>{};
    for (final entry in json.entries) {
      final value = entry.value;
      if (value is! Map<String, dynamic> || value['entity_id'] is! String) continue;
      final tag = value[tagKey] as String?;
      goalies[entry.key] = EventGoalie(
        entityId: value['entity_id'] as String,
        name: value['name'] as String?,
        tag: tag == null || tag.isEmpty ? null : '${tag[0].toUpperCase()}${tag.substring(1)}',
      );
    }
    return goalies;
  }
}

class SportEvent {
  const SportEvent({
    required this.eventId,
    required this.eventDate,
    required this.kickoffTime,
    required this.status,
    required this.week,
    required this.round,
    required this.participants,
    required this.predictionComparison,
    required this.leadersComparison,
    this.prediction,
    this.venueName,
    this.venueCity,
    this.venueState,
    this.wentToOvertime,
    this.decidedByShootout,
    this.goalies = const {},
    this.bettingFavorite,
    this.bettingFavoriteMoneyline,
  });

  final String eventId;
  final String eventDate;
  // Full ISO 8601 kickoff timestamp. Prefer this over eventDate for
  // sorting/display; eventDate is day-only.
  final String? kickoffTime;
  final String status;
  final int? week;
  // Playoff round name (Wild Card/Divisional/Conference Championship/Super
  // Bowl) for a postseason game -- null for regular season, in which case
  // `week` is what the UI should show instead.
  final String? round;
  final List<Participant> participants;
  final PredictionComparison? predictionComparison;
  // Stadium name/city/state. All three are independently nullable: an
  // indoor neutral-site game can be missing state.
  final String? venueName;
  final String? venueCity;
  final String? venueState;
  // Player-prop predicted-vs-actual -- only ever present alongside
  // predictionComparison (both are completed-event-only), same "null
  // means nobody recorded one before the game" condition as that field.
  final EventLeadersComparison? leadersComparison;
  // A scheduled event's current prediction, when the list already had it
  // cached -- null means ask the prediction route (see
  // core/data/events_repository.dart's PredictionSeeds).
  final EventPrediction? prediction;
  // NHL only: how a finished game ended, and each side's probable starting
  // goalie by role. Null/empty for every other sport.
  final bool? wentToOvertime;
  final bool? decidedByShootout;
  final Map<String, EventGoalie> goalies;
  // 'home'/'away': the sportsbook favourite on the pre-game line. Null
  // without a line or for a pick'em.
  final String? bettingFavorite;
  // The favourite's American odds on that line (e.g. -220).
  final int? bettingFavoriteMoneyline;

  /// "FINAL", or "FINAL/OT" / "FINAL/SO" for a game that went past regulation.
  String get finalLabel {
    if (decidedByShootout == true) return 'FINAL/SO';
    return wentToOvertime == true ? 'FINAL/OT' : 'FINAL';
  }

  static EventPrediction? _embeddedPrediction(Object? json) {
    if (json is! Map<String, dynamic>) return null;
    try {
      return EventPrediction.fromJson(json);
    } catch (_) {
      // Not a shape this build understands -- the prediction route still is.
      return null;
    }
  }

  factory SportEvent.fromJson(Map<String, dynamic> json) => SportEvent(
        eventId: json['event_id'] as String,
        eventDate: json['event_date'] as String? ?? '',
        kickoffTime: json['kickoff_time'] as String?,
        status: json['status'] as String? ?? EventStatus.unknown,
        week: json['week'] as int?,
        round: json['round'] as String?,
        participants: (json['participants'] as List<dynamic>? ?? [])
            .map((p) => Participant.fromJson(p as Map<String, dynamic>))
            .toList(),
        predictionComparison: json['prediction_comparison'] != null
            ? PredictionComparison.fromJson(json['prediction_comparison'] as Map<String, dynamic>)
            : null,
        leadersComparison: json['leaders_comparison'] != null
            ? EventLeadersComparison.fromJson(json['leaders_comparison'] as Map<String, dynamic>)
            : null,
        prediction: _embeddedPrediction(json['prediction']),
        venueName: json['venue_name'] as String?,
        venueCity: json['venue_city'] as String?,
        venueState: json['venue_state'] as String?,
        wentToOvertime: json['went_to_overtime'] as bool?,
        decidedByShootout: json['decided_by_shootout'] as bool?,
        goalies: EventGoalie.mapFromJson(json['goalies'], 'status'),
        bettingFavorite: json['betting_favorite'] as String?,
        bettingFavoriteMoneyline: (json['betting_favorite_moneyline'] as num?)?.toInt(),
      );

  Participant get home => participants.firstWhere((p) => p.role == 'home');
  Participant get away => participants.firstWhere((p) => p.role == 'away');

  // "Arrowhead Stadium -- Kansas City, MO", degrading gracefully as pieces
  // go missing. Null only when there's nothing to show, so callers can
  // skip rendering entirely.
  String? get venueLabel {
    final cityState = [venueCity, venueState].whereType<String>().join(', ');
    final parts = [if (venueName != null) venueName!, if (cityState.isNotEmpty) cityState];
    return parts.isEmpty ? null : parts.join(' -- ');
  }
}
