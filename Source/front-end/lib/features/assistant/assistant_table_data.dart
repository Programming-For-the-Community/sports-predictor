import 'package:markdown/markdown.dart' as md;

final _numeric = RegExp(r'^[-+]?\$?[\d,]+(\.\d+)?\s?%?$');
final _clock = RegExp(r'^(\d{1,2}):(\d{2})\s*([AaPp])\.?\s?[Mm]\.?$');
final _predictionHeader = RegExp(r'pick|predict|projected|chance|win\s*(%|prob)', caseSensitive: false);
final _timeHeader = RegExp(r'tip|kick|start|tee|time', caseSensitive: false);

enum _SortKind { clock, number, text }

/// A Markdown table from an assistant answer: its header and body cells,
/// every row padded to the same number of columns.
class AssistantTableData {
  AssistantTableData._(this.title, this.header, this.rows)
      : numeric = [for (var c = 0; c < header.length; c++) rows.isNotEmpty && rows.every((r) => _numericOrBlank(r[c]))];

  factory AssistantTableData.parse(md.Element table, {String? title}) {
    final header = _rows(table, 'thead').firstOrNull ?? const <md.Element>[];
    final body = _rows(table, 'tbody');
    final columns = [header.length, ...body.map((r) => r.length)].fold(0, (a, b) => a > b ? a : b);
    List<md.Element?> padded(List<md.Element> cells) => [for (var c = 0; c < columns; c++) c < cells.length ? cells[c] : null];
    return AssistantTableData._(title, padded(header), [for (final row in body) padded(row)]);
  }

  /// The heading just above the table, if it had one.
  final String? title;
  final List<md.Element?> header;
  final List<List<md.Element?>> rows;

  /// Per column: every body cell is a number or blank.
  final List<bool> numeric;

  int get columnCount => header.length;

  String headerText(int column) => header[column]?.textContent.trim() ?? '';

  String cellText(int row, int column) => rows[row][column]?.textContent.trim() ?? '';

  /// A start-time column ("Tip-off (ET)") other than the first, holding clock times.
  late final int? timeColumn = () {
    for (var c = 1; c < columnCount; c++) {
      if (_timeHeader.hasMatch(headerText(c)) && _kind(c) == _SortKind.clock) return c;
    }
    return null;
  }();

  /// The model's pick column, if there is one.
  late final int? pickColumn = () {
    for (var c = 1; c < columnCount; c++) {
      if (headerText(c).toLowerCase().contains('pick')) return c;
    }
    return null;
  }();

  /// A column reads as a prediction: a pick, a predicted or projected figure, or a win chance.
  bool get looksLikePredictions => [for (var c = 0; c < columnCount; c++) headerText(c)].any(_predictionHeader.hasMatch);

  /// "games", "players" or "teams" from the first column's header, else "rows".
  String rowNoun({int? count}) {
    final first = columnCount == 0 ? '' : headerText(0).toLowerCase();
    final noun = switch (first) {
      _ when first.contains('game') || first.contains('matchup') => 'game',
      _ when first.contains('player') => 'player',
      _ when first.contains('team') => 'team',
      _ => 'row',
    };
    return (count ?? rows.length) == 1 ? noun : '${noun}s';
  }

  /// Body row indexes ordered by [column] (null keeps the answer's order).
  /// Blank cells go last either way; ties keep the answer's order.
  List<int> order(int? column, {required bool ascending}) {
    final indexes = List.generate(rows.length, (i) => i);
    if (column == null) return indexes;
    final kind = _kind(column);
    final keys = [for (var r = 0; r < rows.length; r++) _key(cellText(r, column), kind)];
    indexes.sort((a, b) {
      final ka = keys[a], kb = keys[b];
      if (ka == null || kb == null) return ka == kb ? a.compareTo(b) : (ka == null ? 1 : -1);
      final cmp = ka.compareTo(kb);
      return cmp == 0 ? a.compareTo(b) : (ascending ? cmp : -cmp);
    });
    return indexes;
  }

  String toCsv() {
    String field(String text) => RegExp(r'[",\n]').hasMatch(text) ? '"${text.replaceAll('"', '""')}"' : text;
    return [
      [for (var c = 0; c < columnCount; c++) field(headerText(c))].join(','),
      for (var r = 0; r < rows.length; r++) [for (var c = 0; c < columnCount; c++) field(cellText(r, c))].join(','),
    ].join('\n');
  }

  String toMarkdown() {
    String line(List<String> cells) => '| ${cells.map((t) => t.replaceAll('|', r'\|')).join(' | ')} |';
    return [
      line([for (var c = 0; c < columnCount; c++) headerText(c)]),
      line([for (var c = 0; c < columnCount; c++) numeric[c] ? '---:' : '---']),
      for (var r = 0; r < rows.length; r++) line([for (var c = 0; c < columnCount; c++) cellText(r, c)]),
    ].join('\n');
  }

  _SortKind _kind(int column) {
    final texts = [for (var r = 0; r < rows.length; r++) cellText(r, column)].where((t) => t.isNotEmpty);
    if (texts.isNotEmpty && texts.every(_clock.hasMatch)) return _SortKind.clock;
    return numeric[column] ? _SortKind.number : _SortKind.text;
  }

  static Comparable<Object>? _key(String text, _SortKind kind) {
    if (text.isEmpty) return null;
    switch (kind) {
      case _SortKind.clock:
        final match = _clock.firstMatch(text)!;
        final hour = int.parse(match[1]!) % 12 + (match[3]!.toLowerCase() == 'p' ? 12 : 0);
        return hour * 60 + int.parse(match[2]!);
      case _SortKind.number:
        return double.tryParse(text.replaceAll(RegExp(r'[$,%+\s]'), ''));
      case _SortKind.text:
        return text.toLowerCase();
    }
  }

  static bool _numericOrBlank(md.Element? cell) {
    final text = cell?.textContent.trim() ?? '';
    return text.isEmpty || _numeric.hasMatch(text);
  }

  static List<List<md.Element>> _rows(md.Element table, String section) => [
        for (final part in (table.children ?? const []).whereType<md.Element>().where((e) => e.tag == section))
          for (final row in (part.children ?? const []).whereType<md.Element>()) (row.children ?? const []).whereType<md.Element>().toList(),
      ];
}
