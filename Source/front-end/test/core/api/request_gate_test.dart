import 'dart:async';

import 'package:flutter_test/flutter_test.dart';

import 'package:front_end/core/api/request_gate.dart';

void main() {
  test('runs at most maxInFlight requests at once and the rest in order', () async {
    final gate = RequestGate(2);
    final pending = [for (var i = 0; i < 5; i++) Completer<int>()];
    final started = <int>[];
    final results = [
      for (var i = 0; i < 5; i++)
        gate.run(() {
          started.add(i);
          return pending[i].future;
        }),
    ];

    await Future<void>.delayed(Duration.zero);
    expect(started, [0, 1]);

    pending[1].complete(1);
    await Future<void>.delayed(Duration.zero);
    expect(started, [0, 1, 2]);

    for (final c in pending) {
      if (!c.isCompleted) c.complete(pending.indexOf(c));
    }
    expect(await Future.wait(results), [0, 1, 2, 3, 4]);
    expect(started, [0, 1, 2, 3, 4]);
  });

  test('a failed request frees its place', () async {
    final gate = RequestGate(1);
    await expectLater(gate.run<int>(() async => throw StateError('x')), throwsStateError);
    expect(await gate.run(() async => 7), 7);
  });
}
