import 'package:flutter_test/flutter_test.dart';
import 'package:front_end/features/assistant/assistant_table_data.dart';
import 'package:markdown/markdown.dart' as md;

AssistantTableData _parse(String markdown) {
  final nodes = md.Document(extensionSet: md.ExtensionSet.gitHubFlavored, encodeHtml: false).parseLines(markdown.split('\n'));
  return AssistantTableData.parse(nodes.whereType<md.Element>().firstWhere((e) => e.tag == 'table'));
}

void main() {
  final games = _parse('| Matchup | Tip-off (ET) | Pick | Win % |\n|---|---|---|---|\n'
      '| A @ B | 10:00 PM | B | 55 |\n| C @ D | 7:30 PM | D | 61% |\n| E @ F | 12:00 PM | | |\n| G @ H | 7:00 PM | G, "H" | 58 |');

  test('finds the start-time and pick columns and reads as predictions', () {
    expect(games.timeColumn, 1);
    expect(games.pickColumn, 2);
    expect(games.looksLikePredictions, isTrue);
    expect(games.numeric, [false, false, false, true]);
    expect(games.rowNoun(), 'games');
    expect(games.rowNoun(count: 1), 'game');
  });

  test('sorts clock times as times of day, numbers as numbers, blanks last', () {
    expect(games.order(1, ascending: true), [2, 3, 1, 0]);
    expect(games.order(3, ascending: false), [1, 3, 0, 2]);
    expect(games.order(3, ascending: true), [0, 3, 1, 2]);
    expect(games.order(null, ascending: true), [0, 1, 2, 3]);
  });

  test('copies as CSV with quoting, and as Markdown with numbers right-aligned', () {
    expect(games.toCsv().split('\n').last, 'G @ H,7:00 PM,"G, ""H""",58');
    expect(games.toMarkdown().split('\n')[1], '| --- | --- | --- | ---: |');
  });

  test('an aggregate table does not read as predictions, and short rows are padded', () {
    final costs = _parse('| Service | Cost (\$) |\n|---|---|\n| Lambda | 12.40 |\n| S3 |');
    expect(costs.looksLikePredictions, isFalse);
    expect(costs.timeColumn, isNull);
    expect(costs.cellText(1, 1), '');
    expect(costs.rowNoun(), 'rows');
  });
}
