import 'package:flutter/gestures.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';

import 'package:front_end/core/widgets/team_abbreviation.dart';
import 'package:front_end/static/nfl_team_colors.dart';

Widget _host(Widget child) => MaterialApp(home: Scaffold(body: Center(child: child)));

void main() {
  testWidgets('shows the full name in a tooltip', (tester) async {
    await tester.pumpWidget(_host(const TeamAbbreviation(NflTeam('ALA', null, name: 'Alabama Crimson Tide'))));

    expect(find.text('ALA'), findsOneWidget);
    final tooltip = tester.widget<Tooltip>(find.byType(Tooltip));
    expect(tooltip.message, 'Alabama Crimson Tide');
  });

  testWidgets('hovering reveals the full name', (tester) async {
    await tester.pumpWidget(_host(const TeamAbbreviation(NflTeam('ALA', null, name: 'Alabama Crimson Tide'))));

    final gesture = await tester.createGesture(kind: PointerDeviceKind.mouse);
    await gesture.addPointer(location: Offset.zero);
    addTearDown(gesture.removePointer);
    await gesture.moveTo(tester.getCenter(find.text('ALA')));
    await tester.pump(const Duration(milliseconds: 400));
    await tester.pumpAndSettle();

    expect(find.text('Alabama Crimson Tide'), findsOneWidget);
  });

  testWidgets('no name means no tooltip', (tester) async {
    await tester.pumpWidget(_host(const TeamAbbreviation(NflTeam('ALA', null))));

    expect(find.text('ALA'), findsOneWidget);
    expect(find.byType(Tooltip), findsNothing);
  });

  testWidgets('a name equal to the abbreviation adds no tooltip', (tester) async {
    await tester.pumpWidget(_host(const TeamAbbreviation(NflTeam('USC', null, name: 'USC'))));

    expect(find.byType(Tooltip), findsNothing);
  });
}
