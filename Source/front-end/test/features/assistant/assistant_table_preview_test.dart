import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:front_end/features/assistant/assistant_inline.dart';
import 'package:front_end/features/assistant/assistant_table_data.dart';
import 'package:front_end/features/assistant/assistant_table_preview.dart';
import 'package:markdown/markdown.dart' as md;

AssistantTableData _parse(String markdown) {
  final nodes = md.Document(extensionSet: md.ExtensionSet.gitHubFlavored, encodeHtml: false).parseLines(markdown.split('\n'));
  return AssistantTableData.parse(nodes.whereType<md.Element>().firstWhere((e) => e.tag == 'table'));
}

void main() {
  final table = _parse('| Matchup | Tip-off (ET) | Win % | Away pts | Score error (pts) | Cost (\$) |\n|---|---|---|---|---|---|\n'
      '| BOS @ NYK | 7:30 PM | 58 | 112.4 | 9.8 | 1.20 |');

  String label(int column) => columnLayout(table, column, TextScaler.noScaling).label;

  testWidgets('a long header over short values wraps once, at the space that balances its two lines', (tester) async {
    expect(label(4), 'SCORE ERROR\n(PTS)');
    expect(label(3), 'AWAY\nPTS');
  });

  testWidgets('a header never breaks inside a word or at a hyphen', (tester) async {
    expect(label(1), 'TIP-OFF\n(ET)');
  });

  testWidgets('a header stays whole when a line would hold only a symbol or unit', (tester) async {
    expect(label(2), 'WIN %');
    expect(label(5), 'COST (\$)');
  });

  testWidgets('a header no wider than its values stays on one line', (tester) async {
    expect(label(0), 'MATCHUP');
  });

  testWidgets('a wrapped header narrows its column to its longer line', (tester) async {
    final wrapped = columnLayout(table, 4, TextScaler.noScaling).width;
    expect(wrapped, lessThan(textWidth('SCORE ERROR (PTS)', answerLabel, TextScaler.noScaling)));
  });
}
