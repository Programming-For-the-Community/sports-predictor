import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:front_end/features/assistant/assistant_markdown.dart';
import 'package:front_end/features/assistant/assistant_table_preview.dart';
import 'package:two_dimensional_scrollables/two_dimensional_scrollables.dart';

Widget _wrap(String text, {double width = 360, bool fromPredictions = false}) => MaterialApp(
      home: Scaffold(
        body: Center(
          child: SizedBox(
            width: width,
            child: SingleChildScrollView(child: AssistantMarkdown(text, fromPredictions: fromPredictions)),
          ),
        ),
      ),
    );

String _plain(WidgetTester tester) => tester
    .widgetList<RichText>(find.byType(RichText))
    .map((r) => r.text.toPlainText())
    .join('\n');

/// Lays the test screen out as a phone (390 wide) or a desktop browser.
void _screen(WidgetTester tester, Size size) {
  tester.view.physicalSize = size;
  tester.view.devicePixelRatio = 1;
  addTearDown(tester.view.reset);
}

const _phone = Size(390, 844);
const _desktop = Size(1400, 900);

const _predictions = '| Matchup | Tip-off (ET) | Pick | Win % | Away pts | Home pts | Total | Margin |\n'
    '|---|---|---|---|---|---|---|---|\n'
    '| BOS @ NYK | 7:30 PM | NYK | 58 | 112.4 | 115.1 | 227.5 | 2.7 |\n'
    '| MIL @ CLE | 7:00 PM | CLE | 64 | 108.9 | 114.6 | 223.5 | 5.7 |\n'
    '| LAL @ PHX | 10:00 PM | PHX | 55 | 113.0 | 114.8 | 227.8 | 1.8 |\n'
    '| DEN @ OKC | 8:00 PM | OKC | 61 | 110.2 | 114.3 | 224.5 | 4.1 |\n'
    '| CHI @ DET | 7:00 PM | DET | 66 | 105.2 | 112.8 | 218.0 | 7.6 |';

Finder _inTable(String text) => find.descendant(of: find.byType(TableView), matching: find.text(text));

double _top(WidgetTester tester, String text) => tester.getTopLeft(_inTable(text)).dy;

void main() {
  testWidgets('bold, lists and headings render without their Markdown symbols', (tester) async {
    await tester.pumpWidget(_wrap('**2,566 blocked requests** in the last 30 days.\n\n### Top locations\n\n- United States\n- Hong Kong'));

    final text = _plain(tester);
    expect(text, contains('2,566 blocked requests in the last 30 days.'));
    expect(text, contains('TOP LOCATIONS'));
    expect(text, contains('United States'));
    expect(text, isNot(contains('**')));
    expect(text, isNot(contains('###')));
  });

  testWidgets('a table that fits renders whole as a grid, numbers right-aligned, with nothing to open', (tester) async {
    await tester.pumpWidget(_wrap('| Country | Blocks | Share |\n|---|---|---|\n| United States | 2,054 | 80.0% |\n| Hong Kong | 277 | 10.8% |'));

    expect(find.byType(Table), findsOneWidget);
    expect(_plain(tester), isNot(contains('|')));
    expect(find.text('COUNTRY'), findsOneWidget);
    expect(find.textContaining('VIEW FULL TABLE'), findsNothing);
    final blocks = tester.widget<RichText>(find.byWidgetPredicate((w) => w is RichText && w.text.toPlainText() == '2,054'));
    expect(blocks.textAlign, TextAlign.right);
    final country = tester.widget<RichText>(find.byWidgetPredicate((w) => w is RichText && w.text.toPlainText() == 'United States'));
    expect(country.textAlign, TextAlign.left);
  });

  testWidgets('a wide table shows its leading columns in a phone-width card and opens whole in a full-screen page', (tester) async {
    _screen(tester, _phone);
    await tester.pumpWidget(_wrap(
      '| Game | Pick | Win % | Margin | Total | Spread |\n|---|---|---|---|---|---|\n| Kansas City Chiefs @ New York Jets | KC | 77% | 9.1 | 45.2 | 8.5 |',
      width: 320,
    ));

    expect(tester.takeException(), isNull);
    expect(find.text('TOTAL'), findsNothing);
    expect(find.textContaining('SHOWING'), findsOneWidget);

    await tester.tap(find.text('VIEW FULL TABLE · 6 COLUMNS · 1 GAME'));
    await tester.pumpAndSettle();

    expect(find.byType(Dialog), findsNothing);
    final table = tester.widget<TableView>(find.byType(TableView));
    expect((table.delegate as TableCellBuilderDelegate).columnCount, 6);

    await tester.tap(find.byTooltip('Close'));
    await tester.pumpAndSettle();
    expect(find.byType(TableView), findsNothing);
  });

  testWidgets('several predictions show as cards on a phone and open as cards with a switch to the table', (tester) async {
    _screen(tester, _phone);
    await tester.pumpWidget(_wrap(_predictions, width: 350, fromPredictions: true));

    expect(find.byType(PredictionCard), findsNWidgets(3));
    expect(find.byType(Table), findsNothing);

    await tester.tap(find.text('VIEW ALL 5 GAMES · 2 MORE'));
    await tester.pumpAndSettle();

    expect(find.byType(PredictionCard), findsNWidgets(5));
    expect(find.byType(TableView), findsNothing);

    await tester.tap(find.text('Table'));
    await tester.pumpAndSettle();
    expect(find.byType(TableView), findsOneWidget);
  });

  testWidgets('the same table from other lookups stays a table', (tester) async {
    _screen(tester, _phone);
    await tester.pumpWidget(_wrap(_predictions, width: 350));

    expect(find.byType(PredictionCard), findsNothing);
    expect(find.byType(Table), findsOneWidget);
  });

  testWidgets('one or two predictions stay a table', (tester) async {
    _screen(tester, _phone);
    final two = _predictions.split('\n').take(4).join('\n');
    await tester.pumpWidget(_wrap(two, width: 350, fromPredictions: true));

    expect(find.byType(PredictionCard), findsNothing);
    expect(find.textContaining('VIEW FULL TABLE'), findsOneWidget);
  });

  testWidgets('aggregate figures from a prediction lookup stay a table', (tester) async {
    _screen(tester, _phone);
    await tester.pumpWidget(_wrap(
      '| Conference | Games | Upsets |\n|---|---|---|\n| SEC | 40 | 6 |\n| Big Ten | 38 | 4 |\n| ACC | 35 | 5 |',
      width: 350,
      fromPredictions: true,
    ));

    expect(find.byType(PredictionCard), findsNothing);
    expect(find.byType(Table), findsOneWidget);
  });

  testWidgets('on a wide screen the cards lay out three across and open in a dialog', (tester) async {
    _screen(tester, _desktop);
    await tester.pumpWidget(_wrap(_predictions, width: 780, fromPredictions: true));

    expect(find.byType(PredictionCard), findsNWidgets(5));
    final first = tester.getTopLeft(find.byType(PredictionCard).at(0));
    final third = tester.getTopLeft(find.byType(PredictionCard).at(2));
    expect(third.dy, first.dy);

    await tester.tap(find.text('VIEW ALL DETAILS'));
    await tester.pumpAndSettle();
    expect(find.byType(Dialog), findsOneWidget);
    expect(find.text('COPY CSV'), findsOneWidget);
  });

  testWidgets('a header sorts the full table, numbers high to low first, and again flips it', (tester) async {
    _screen(tester, _desktop);
    await tester.pumpWidget(_wrap(_predictions, width: 780, fromPredictions: true));
    await tester.tap(find.text('VIEW ALL DETAILS'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Table'));
    await tester.pumpAndSettle();

    await tester.tap(_inTable('WIN %'));
    await tester.pumpAndSettle();
    expect(_top(tester, 'CHI @ DET'), lessThan(_top(tester, 'LAL @ PHX')));

    await tester.tap(_inTable('WIN %'));
    await tester.pumpAndSettle();
    expect(_top(tester, 'LAL @ PHX'), lessThan(_top(tester, 'CHI @ DET')));

    await tester.tap(_inTable('TIP-OFF\n(ET)'));
    await tester.pumpAndSettle();
    expect(_top(tester, 'BOS @ NYK'), lessThan(_top(tester, 'LAL @ PHX')));
    expect(_top(tester, 'MIL @ CLE'), lessThan(_top(tester, 'BOS @ NYK')));
  });

  testWidgets('Copy CSV puts the table on the clipboard', (tester) async {
    _screen(tester, _desktop);
    String? copied;
    tester.binding.defaultBinaryMessenger.setMockMethodCallHandler(SystemChannels.platform, (call) async {
      if (call.method == 'Clipboard.setData') copied = (call.arguments as Map)['text'] as String;
      return null;
    });
    addTearDown(() => tester.binding.defaultBinaryMessenger.setMockMethodCallHandler(SystemChannels.platform, null));

    await tester.pumpWidget(_wrap(_predictions, width: 780, fromPredictions: true));
    await tester.tap(find.text('VIEW ALL DETAILS'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('COPY CSV'));
    await tester.pump();

    expect(copied, startsWith('Matchup,Tip-off (ET),Pick,Win %'));
    expect(find.text('COPIED'), findsOneWidget);
    await tester.pump(const Duration(seconds: 3));
    expect(find.text('COPY CSV'), findsOneWidget);
  });

  testWidgets('a plain sentence stays a sentence', (tester) async {
    await tester.pumpWidget(_wrap('The model expects Kansas City to win about 77 times in 100.'));

    expect(find.byType(Table), findsNothing);
    expect(_plain(tester), 'The model expects Kansas City to win about 77 times in 100.');
  });
}
