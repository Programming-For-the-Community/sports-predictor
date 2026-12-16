import 'dart:math';

import 'package:flutter/foundation.dart';

/// When a game's still-computing or stale prediction is asked for again:
/// the server's wait, doubled per retry up to [maxRetryDelay], plus 0-40%
/// jitter so a list of games doesn't re-request in the same tick. A list
/// whose games are all computing slows its polling instead of re-requesting
/// every game every few seconds.
const maxRetryDelay = Duration(seconds: 60);
// A game's retry count starts over once its first retry is this old.
const _retryWindow = Duration(minutes: 10);

// Per game, kept outside the widgets: a row's retry widget can be rebuilt
// fresh after each retry, which would otherwise reset the backoff.
final Map<String, ({int retries, DateTime since})> _retriesByGame = {};
final Random _random = Random();

@visibleForTesting
void resetPredictionRetries() => _retriesByGame.clear();

int _retries(String game) {
  final seen = _retriesByGame[game];
  if (seen == null || DateTime.now().difference(seen.since) > _retryWindow) return 0;
  return seen.retries;
}

Duration predictionRetryDelay(String sport, String eventId, int retryAfterSeconds) {
  final baseMs = min(retryAfterSeconds * 1000 * (1 << min(_retries('$sport/$eventId'), 6)), maxRetryDelay.inMilliseconds);
  return Duration(milliseconds: baseMs + _random.nextInt((baseMs * 0.4).round() + 1));
}

void countPredictionRetry(String sport, String eventId) {
  final game = '$sport/$eventId';
  final retries = _retries(game);
  _retriesByGame[game] = (retries: retries + 1, since: retries == 0 ? DateTime.now() : _retriesByGame[game]!.since);
}
