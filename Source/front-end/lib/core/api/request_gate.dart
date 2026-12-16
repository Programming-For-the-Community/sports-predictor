import 'dart:async';
import 'dart:collection';

/// Runs at most [maxInFlight] requests at once; the rest wait their turn in
/// order. A games list watches every game's prediction, so without this a
/// cold cache sends one request per game in the same instant and trips the
/// API's rate limit.
class RequestGate {
  RequestGate(this.maxInFlight);

  final int maxInFlight;
  int _inFlight = 0;
  final Queue<Completer<void>> _waiting = Queue();

  Future<T> run<T>(Future<T> Function() request) async {
    if (_inFlight >= maxInFlight) {
      final turn = Completer<void>();
      _waiting.add(turn);
      await turn.future;
    } else {
      _inFlight++;
    }
    try {
      return await request();
    } finally {
      if (_waiting.isNotEmpty) {
        _waiting.removeFirst().complete();
      } else {
        _inFlight--;
      }
    }
  }
}

/// Shared by every sport's per-event prediction request.
final predictionRequestGate = RequestGate(6);
