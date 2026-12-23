import 'dart:math' as math;

import 'package:flutter/material.dart';

import '../../core/theme/app_colors.dart';
import '../../core/theme/app_text_styles.dart';
import 'assistant_inline.dart';
import 'assistant_table_data.dart';
import 'assistant_table_view.dart';

/// The tools whose answers list predictions.
const predictionTools = {'find_games', 'find_predictions', 'list_events', 'get_event_prediction'};

/// Prediction tables of at least this many rows show as cards.
const cardRowMinimum = 3;

/// At or past this width a preview lays cards three across and shows more rows.
const widePreviewWidth = 600.0;

const _columnGap = 12.0;

/// Whether a table answers with several predictions, so it shows as cards.
bool showsAsCards(AssistantTableData data, {required bool fromPredictions}) =>
    fromPredictions && data.rows.length >= cardRowMinimum && data.looksLikePredictions;

/// A body cell's style: numbers in mono, the model's pick in cyan.
TextStyle tableCellStyle(AssistantTableData data, int column) {
  if (data.numeric[column]) return answerMono;
  if (column == data.pickColumn) return answerBody.copyWith(fontSize: 14, fontWeight: FontWeight.w600, color: AppColors.cyan);
  return answerBody.copyWith(fontSize: 14, color: column == 0 ? AppColors.ink : null);
}

double textWidth(String text, TextStyle style, TextScaler scaler) =>
    (TextPainter(text: TextSpan(text: text, style: style), textDirection: TextDirection.ltr, textScaler: scaler, maxLines: 1)..layout()).width;

/// A column's header as laid out over its values, and the width they share.
class ColumnLayout {
  const ColumnLayout(this.label, this.width);

  /// The upper-case header, with at most one line break.
  final String label;
  final double width;

  bool get wraps => label.contains('\n');
}

/// Lays out a column's header over its values. A header wider than its values
/// wraps onto a second line, only at a space and only once, at the space that
/// leaves the two lines closest in width (the later one on a tie, so a unit
/// such as "(PTS)" takes the second line): when that saves at least a fifth of
/// its width and each line keeps two letters or digits ("WIN %" stays whole).
ColumnLayout columnLayout(AssistantTableData data, int column, TextScaler scaler) {
  final header = data.headerText(column).toUpperCase();
  final style = tableCellStyle(data, column).copyWith(fontWeight: FontWeight.w700);
  var cells = 0.0;
  for (var r = 0; r < data.rows.length; r++) {
    cells = math.max(cells, textWidth(data.cellText(r, column), style, scaler));
  }
  final oneLine = textWidth(header, answerLabel, scaler);
  if (cells >= oneLine) return ColumnLayout(header, cells + 1);
  final words = header.split(RegExp(r'\s+'));
  String? best;
  var bestWidth = oneLine;
  for (var i = 1; i < words.length; i++) {
    final first = words.take(i).join(' ');
    final second = words.skip(i).join(' ');
    if (!_holdsALine(first) || !_holdsALine(second)) continue;
    final width = math.max(textWidth(first, answerLabel, scaler), textWidth(second, answerLabel, scaler));
    if (width <= bestWidth) {
      bestWidth = width;
      best = '$first\n$second';
    }
  }
  if (best == null || bestWidth > oneLine * 0.8) return ColumnLayout(header, oneLine + 1);
  return ColumnLayout(best, math.max(cells, bestWidth) + 1);
}

bool _holdsALine(String line) => RegExp(r'[A-Za-z0-9]').allMatches(line).length >= 2;

/// An answer's table in the chat card: whole when it fits, else its leading
/// columns and first rows with a button that opens the rest. A table of
/// several predictions shows as cards instead.
class AssistantTablePreview extends StatelessWidget {
  const AssistantTablePreview(this.data, {super.key, required this.cards});

  final AssistantTableData data;
  final bool cards;

  @override
  Widget build(BuildContext context) {
    if (data.columnCount == 0) return const SizedBox.shrink();
    return LayoutBuilder(
      builder: (context, constraints) => cards ? _cardsPreview(context, constraints.maxWidth) : _tablePreview(context, constraints.maxWidth),
    );
  }

  Widget _tablePreview(BuildContext context, double width) {
    final scaler = MediaQuery.textScalerOf(context);
    final rowLimit = width < widePreviewWidth ? 6 : 8;
    final shownRows = math.min(rowLimit, data.rows.length);
    if (shownRows == data.rows.length && _fittingColumns(width, scaler) == data.columnCount) {
      return _grid(context, data.columnCount, shownRows);
    }
    final columns = _fittingColumns(width - 30, scaler);
    final hidden = [
      if (columns < data.columnCount) '$columns OF ${data.columnCount} COLUMNS',
      if (shownRows < data.rows.length) '$shownRows OF ${data.rows.length} ROWS',
    ];
    return _Framed(
      children: [
        Padding(
          padding: const EdgeInsets.only(left: 14, right: 2),
          child: Row(
            children: [
              Expanded(child: Text('SHOWING ${hidden.join(' · ')}', style: answerLabel)),
              IconButton(
                onPressed: () => _open(context),
                tooltip: 'Open full table',
                icon: const Icon(Icons.open_in_full, size: 18, color: AppColors.inkSub),
              ),
            ],
          ),
        ),
        Padding(padding: const EdgeInsets.fromLTRB(14, 0, 14, 4), child: _grid(context, columns, shownRows)),
        _OpenButton(
          label: 'VIEW FULL TABLE · ${data.columnCount} COLUMNS · ${data.rows.length} ${data.rowNoun().toUpperCase()}',
          onPressed: () => _open(context),
          framed: false,
        ),
      ],
    );
  }

  Widget _cardsPreview(BuildContext context, double width) {
    final across = width >= widePreviewWidth ? 3 : 1;
    final shown = math.min(across == 1 ? 3 : 6, data.rows.length);
    const gap = 10.0;
    final cardWidth = (width - gap * (across - 1)) / across;
    final hiddenFields = PredictionCard.fieldColumns(data).length > PredictionCard.previewFields;
    final more = data.rows.length - shown;
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        Wrap(
          spacing: gap,
          runSpacing: 8,
          children: [
            for (var r = 0; r < shown; r++) SizedBox(width: cardWidth, child: PredictionCard(data, r, fieldLimit: PredictionCard.previewFields)),
          ],
        ),
        if (more > 0 || hiddenFields) ...[
          const SizedBox(height: 8),
          _OpenButton(
            label: more > 0
                ? 'VIEW ALL ${data.rows.length} ${data.rowNoun().toUpperCase()} · $more MORE'
                : 'VIEW ALL DETAILS',
            onPressed: () => _open(context),
            framed: true,
          ),
        ],
      ],
    );
  }

  void _open(BuildContext context) => openAssistantTable(context, data, cards: cards);

  /// How many leading columns fit [width], the first allowed to wrap.
  int _fittingColumns(double width, TextScaler scaler) {
    var used = 0.0;
    var count = 0;
    for (var c = 0; c < data.columnCount; c++) {
      final text = columnLayout(data, c, scaler).width;
      final needed = c == 0 ? math.min(text, width * 0.45) : text + _columnGap;
      if (count > 0 && used + needed > width) break;
      used += needed;
      count++;
    }
    return count;
  }

  Widget _grid(BuildContext context, int columns, int rows) {
    final scaler = MediaQuery.textScalerOf(context);
    final layouts = [for (var c = 0; c < columns; c++) columnLayout(data, c, scaler)];
    Widget cell(int? row, int column) {
      final element = row == null ? data.header[column] : data.rows[row][column];
      final align = data.numeric[column] ? TextAlign.right : TextAlign.left;
      return Padding(
        padding: EdgeInsets.fromLTRB(column == 0 ? 0 : _columnGap, 7, 0, 7),
        child: element == null
            ? const Text('')
            : row == null
                ? Text(layouts[column].label, textAlign: align, softWrap: column == 0, style: answerLabel)
                : Text.rich(TextSpan(children: markdownInline(element.children ?? const [])), textAlign: align, style: tableCellStyle(data, column)),
      );
    }

    TableRow line(int? row) => TableRow(
          decoration: const BoxDecoration(border: Border(bottom: BorderSide(color: AppColors.border))),
          children: [for (var c = 0; c < columns; c++) cell(row, c)],
        );

    final hasHeader = data.header.any((h) => h != null);
    return Table(
      defaultVerticalAlignment: TableCellVerticalAlignment.middle,
      columnWidths: {
        0: const FlexColumnWidth(),
        for (var c = 1; c < columns; c++) c: FixedColumnWidth(layouts[c].width + _columnGap),
      },
      children: [if (hasHeader) line(null), for (var r = 0; r < rows; r++) line(r)],
    );
  }
}

/// One row of a prediction table as a card: its first column as the title,
/// a start time beside it, and the other columns as labelled fields.
class PredictionCard extends StatelessWidget {
  const PredictionCard(this.data, this.row, {super.key, this.fieldLimit});

  final AssistantTableData data;
  final int row;

  /// Show only this many leading fields; null shows them all.
  final int? fieldLimit;

  static const previewFields = 3;
  static const _fieldsAcross = 3;

  /// The columns shown as fields: all but the title and the start time.
  static List<int> fieldColumns(AssistantTableData data) => [
        for (var c = 1; c < data.columnCount; c++)
          if (c != data.timeColumn) c,
      ];

  @override
  Widget build(BuildContext context) {
    final all = fieldColumns(data);
    final fields = fieldLimit == null ? all : all.take(fieldLimit!).toList();
    final time = data.timeColumn;
    return Container(
      padding: const EdgeInsets.fromLTRB(14, 12, 14, 12),
      decoration: BoxDecoration(
        color: AppColors.inset,
        border: Border.all(color: AppColors.border),
        borderRadius: BorderRadius.circular(12),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Row(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Expanded(
                child: Text.rich(
                  TextSpan(children: markdownInline(data.rows[row][0]?.children ?? const [])),
                  style: AppTextStyles.sectionTitle().copyWith(fontSize: 15),
                ),
              ),
              if (time != null) ...[
                const SizedBox(width: 8),
                Text(data.cellText(row, time), style: answerMono.copyWith(fontSize: 12, color: AppColors.inkSub)),
              ],
            ],
          ),
          for (var start = 0; start < fields.length; start += _fieldsAcross) ...[
            const SizedBox(height: 10),
            Row(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                for (var i = start; i < start + _fieldsAcross; i++)
                  Expanded(child: i < fields.length ? _field(fields[i], emphasis: i < previewFields) : const SizedBox.shrink()),
              ],
            ),
          ],
        ],
      ),
    );
  }

  Widget _field(int column, {required bool emphasis}) {
    final style = tableCellStyle(data, column);
    return Padding(
      padding: const EdgeInsets.only(right: 8),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text(data.headerText(column).toUpperCase(), style: answerLabel.copyWith(fontSize: 10.5)),
          const SizedBox(height: 2),
          Text.rich(
            TextSpan(children: markdownInline(data.rows[row][column]?.children ?? const [])),
            style: emphasis ? style.copyWith(fontSize: 15, fontWeight: FontWeight.w600) : style.copyWith(color: AppColors.inkMid),
          ),
        ],
      ),
    );
  }
}

class _Framed extends StatelessWidget {
  const _Framed({required this.children});

  final List<Widget> children;

  @override
  Widget build(BuildContext context) => Container(
        clipBehavior: Clip.antiAlias,
        decoration: BoxDecoration(border: Border.all(color: AppColors.border), borderRadius: BorderRadius.circular(12)),
        child: Column(crossAxisAlignment: CrossAxisAlignment.stretch, children: children),
      );
}

/// The cyan "View full table" / "View all" button.
class _OpenButton extends StatelessWidget {
  const _OpenButton({required this.label, required this.onPressed, required this.framed});

  final String label;
  final VoidCallback onPressed;

  /// A rounded button of its own, rather than the footer of a framed table.
  final bool framed;

  @override
  Widget build(BuildContext context) {
    final ShapeBorder shape = framed
        ? RoundedRectangleBorder(borderRadius: BorderRadius.circular(12), side: BorderSide(color: AppColors.cyan.withValues(alpha: 0.25)))
        : const Border(top: BorderSide(color: AppColors.border));
    return Material(
      color: AppColors.cyan.withValues(alpha: 0.06),
      shape: shape,
      child: InkWell(
        onTap: onPressed,
        customBorder: shape,
        child: ConstrainedBox(
          constraints: const BoxConstraints(minHeight: 46),
          child: Padding(
            padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
            child: Row(
              mainAxisAlignment: MainAxisAlignment.center,
              children: [
                const Icon(Icons.open_in_full, size: 15, color: AppColors.cyan),
                const SizedBox(width: 8),
                Flexible(
                  child: Text(label, textAlign: TextAlign.center, style: AppTextStyles.microLabel(color: AppColors.cyan).copyWith(fontSize: 12, letterSpacing: 1.2)),
                ),
              ],
            ),
          ),
        ),
      ),
    );
  }
}
