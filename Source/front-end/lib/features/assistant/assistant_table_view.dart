import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:two_dimensional_scrollables/two_dimensional_scrollables.dart';

import '../../core/theme/app_colors.dart';
import '../../core/theme/app_text_styles.dart';
import 'assistant_inline.dart';
import 'assistant_table_data.dart';
import 'assistant_table_preview.dart';

/// At or past this screen width the full view is a centered dialog; below
/// it, a full-screen page.
const wideTableScreen = 600.0;

const _headerHeight = 44.0;
const _wrappedHeaderHeight = 60.0;
const _rowHeight = 46.0;
const _cellPadding = 16.0;
const _sortIconRoom = 18.0;
const _minColumn = 64.0;
const _maxColumn = 320.0;
const _cardMinWidth = 280.0;

final _pinnedColor = Color.alphaBlend(AppColors.inset, AppColors.bg);

/// Opens an answer's whole table: full screen on a phone, a dialog of up to
/// 1200 px on a wider screen.
Future<void> openAssistantTable(BuildContext context, AssistantTableData data, {required bool cards}) {
  if (MediaQuery.sizeOf(context).width >= wideTableScreen) {
    return showDialog<void>(
      context: context,
      builder: (context) => Dialog(
        backgroundColor: AppColors.bg,
        surfaceTintColor: Colors.transparent,
        insetPadding: const EdgeInsets.symmetric(horizontal: 40, vertical: 32),
        clipBehavior: Clip.antiAlias,
        shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(18), side: const BorderSide(color: AppColors.borderRaised)),
        child: ConstrainedBox(
          constraints: const BoxConstraints(maxWidth: 1200),
          child: AssistantTableView(data: data, cards: cards, wide: true),
        ),
      ),
    );
  }
  return Navigator.of(context).push(MaterialPageRoute<void>(
    fullscreenDialog: true,
    builder: (context) => Scaffold(
      backgroundColor: AppColors.bg,
      body: SafeArea(child: AssistantTableView(data: data, cards: cards, wide: false)),
    ),
  ));
}

/// An answer's whole table, sortable by any column, its header row and first
/// column fixed while it scrolls. A table of several predictions opens as
/// cards, with a switch to the table.
class AssistantTableView extends StatefulWidget {
  const AssistantTableView({super.key, required this.data, required this.cards, required this.wide});

  final AssistantTableData data;

  /// Opens as cards, and offers the Cards / Table switch.
  final bool cards;

  /// Laid out as a dialog sized to its content rather than a full page.
  final bool wide;

  @override
  State<AssistantTableView> createState() => _AssistantTableViewState();
}

class _AssistantTableViewState extends State<AssistantTableView> {
  late bool _showCards = widget.cards;
  int? _sortColumn;
  bool _ascending = true;
  String? _copied;
  Timer? _copiedTimer;

  AssistantTableData get _data => widget.data;

  @override
  void dispose() {
    _copiedTimer?.cancel();
    super.dispose();
  }

  /// A new column sorts numbers high to low and text A to Z; again flips it.
  void _sort(int column) => setState(() {
        if (_sortColumn == column) {
          _ascending = !_ascending;
        } else {
          _sortColumn = column;
          _ascending = !_data.numeric[column];
        }
      });

  Future<void> _copy(String format) async {
    await Clipboard.setData(ClipboardData(text: format == 'csv' ? _data.toCsv() : _data.toMarkdown()));
    if (!mounted) return;
    setState(() => _copied = format);
    _copiedTimer?.cancel();
    _copiedTimer = Timer(const Duration(seconds: 2), () {
      if (mounted) setState(() => _copied = null);
    });
  }

  String get _title => _data.title ?? (widget.cards ? 'All ${_data.rows.length} ${_data.rowNoun()}' : 'Full table');

  String get _subtitle {
    final rows = '${_data.rows.length} ${_data.rowNoun()}';
    if (_showCards) return rows;
    return '$rows · ${_data.columnCount} columns · ${widget.wide ? 'click' : 'tap'} a header to sort';
  }

  @override
  Widget build(BuildContext context) {
    final body = _showCards ? _cardsBody() : _tableBody();
    return Column(
      mainAxisSize: widget.wide ? MainAxisSize.min : MainAxisSize.max,
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        widget.wide ? _wideToolbar() : _phoneToolbar(),
        const Divider(height: 1, color: AppColors.border),
        if (widget.wide)
          Flexible(child: _showCards ? body : ConstrainedBox(constraints: BoxConstraints(maxHeight: _tableHeight), child: body))
        else
          Expanded(child: body),
      ],
    );
  }

  late final List<ColumnLayout> _layouts = [
    for (var c = 0; c < _data.columnCount; c++) columnLayout(_data, c, MediaQuery.textScalerOf(context)),
  ];

  double get _headerRowHeight => _layouts.any((l) => l.wraps) ? _wrappedHeaderHeight : _headerHeight;

  double get _tableHeight => _headerRowHeight + _data.rows.length * _rowHeight + 1;

  Widget _titleBlock(double size) => Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        mainAxisSize: MainAxisSize.min,
        children: [
          Text(_title, maxLines: 1, overflow: TextOverflow.ellipsis, style: AppTextStyles.sectionTitle().copyWith(fontSize: size)),
          const SizedBox(height: 2),
          Text(_subtitle, maxLines: 1, overflow: TextOverflow.ellipsis, style: answerMono.copyWith(fontSize: 11.5, color: AppColors.inkSub)),
        ],
      );

  Widget _closeButton() => IconButton(
        onPressed: () => Navigator.of(context).maybePop(),
        tooltip: 'Close',
        icon: const Icon(Icons.close, color: AppColors.ink),
      );

  Widget _phoneToolbar() {
    final portrait = MediaQuery.orientationOf(context) == Orientation.portrait;
    return Padding(
      padding: const EdgeInsets.fromLTRB(4, 6, 4, 6),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Row(
            children: [
              _closeButton(),
              Expanded(child: _titleBlock(16)),
              PopupMenuButton<String>(
                tooltip: 'Copy table',
                color: AppColors.menu,
                onSelected: _copy,
                icon: Icon(_copied == null ? Icons.content_copy : Icons.check, size: 20, color: _copied == null ? AppColors.inkMid : AppColors.cyan),
                itemBuilder: (context) => [
                  PopupMenuItem(value: 'csv', child: Text('Copy as CSV', style: answerBody)),
                  PopupMenuItem(value: 'md', child: Text('Copy as Markdown', style: answerBody)),
                ],
              ),
            ],
          ),
          if (widget.cards || (portrait && _data.columnCount > 3))
            Padding(
              padding: const EdgeInsets.fromLTRB(12, 4, 12, 4),
              child: Row(
                children: [
                  if (widget.cards) ...[
                    _ViewSwitch(cards: _showCards, onChanged: (cards) => setState(() => _showCards = cards)),
                    const SizedBox(width: 12),
                  ],
                  Expanded(
                    child: !_showCards && portrait && _data.columnCount > 3
                        ? Row(
                            mainAxisAlignment: MainAxisAlignment.end,
                            children: [
                              const Icon(Icons.screen_rotation, size: 14, color: AppColors.inkSub),
                              const SizedBox(width: 6),
                              Flexible(
                                child: Text('Turn sideways for more',
                                    maxLines: 1, overflow: TextOverflow.ellipsis, style: answerMono.copyWith(fontSize: 11, color: AppColors.inkSub)),
                              ),
                            ],
                          )
                        : const SizedBox.shrink(),
                  ),
                ],
              ),
            ),
        ],
      ),
    );
  }

  /// Title, view switch, copy buttons and close on one line; on a narrower
  /// dialog the switch and copy buttons move to a second line.
  Widget _wideToolbar() => LayoutBuilder(builder: (context, constraints) {
        final controls = [
          if (widget.cards) _ViewSwitch(cards: _showCards, onChanged: (cards) => setState(() => _showCards = cards)),
          _CopyButton(label: _copied == 'csv' ? 'COPIED' : 'COPY CSV', onPressed: () => _copy('csv')),
          _CopyButton(label: _copied == 'md' ? 'COPIED' : 'COPY MARKDOWN', onPressed: () => _copy('md')),
        ];
        final oneLine = constraints.maxWidth >= 820;
        return Padding(
          padding: const EdgeInsets.fromLTRB(24, 14, 12, 14),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Row(
                children: [
                  Expanded(child: _titleBlock(19)),
                  if (oneLine)
                    for (final control in controls) Padding(padding: const EdgeInsets.only(left: 8), child: control),
                  const SizedBox(width: 4),
                  _closeButton(),
                ],
              ),
              if (!oneLine) ...[
                const SizedBox(height: 10),
                Wrap(spacing: 8, runSpacing: 8, crossAxisAlignment: WrapCrossAlignment.center, children: controls),
              ],
            ],
          ),
        );
      });

  Widget _cardsBody() => LayoutBuilder(builder: (context, constraints) {
        const gap = 12.0;
        final width = constraints.maxWidth - 32;
        final across = widget.wide ? (width / _cardMinWidth).floor().clamp(1, 4) : 1;
        final cardWidth = (width - gap * (across - 1)) / across;
        return SingleChildScrollView(
          padding: const EdgeInsets.fromLTRB(16, 12, 16, 24),
          child: Wrap(
            spacing: gap,
            runSpacing: 10,
            children: [
              for (final row in _data.order(_sortColumn, ascending: _ascending))
                SizedBox(width: cardWidth, child: PredictionCard(_data, row)),
            ],
          ),
        );
      });

  Widget _tableBody() => LayoutBuilder(builder: (context, constraints) {
        final widths = _columnWidths(constraints.maxWidth);
        final order = _data.order(_sortColumn, ascending: _ascending);
        return TableView.builder(
          pinnedRowCount: 1,
          pinnedColumnCount: _data.columnCount > 1 ? 1 : 0,
          columnCount: _data.columnCount,
          rowCount: _data.rows.length + 1,
          columnBuilder: (column) => TableSpan(extent: FixedTableSpanExtent(widths[column])),
          rowBuilder: (row) => TableSpan(extent: FixedTableSpanExtent(row == 0 ? _headerRowHeight : _rowHeight)),
          cellBuilder: (context, vicinity) => TableViewCell(
            child: vicinity.row == 0 ? _headerCell(vicinity.column) : _bodyCell(order[vicinity.row - 1], vicinity.column),
          ),
        );
      });

  /// Each column as wide as its widest text, within limits; spare width is
  /// shared out so a table narrower than the view still fills it.
  List<double> _columnWidths(double available) {
    final widths = [
      for (var c = 0; c < _data.columnCount; c++)
        (_layouts[c].width + 2 * _cellPadding + _sortIconRoom).clamp(_minColumn, _maxColumn).toDouble(),
    ];
    final spare = available - widths.fold(0.0, (a, b) => a + b);
    if (spare <= 0) return widths;
    return [for (final w in widths) w + spare / widths.length];
  }

  Border _cellBorder(int column) => Border(
        bottom: const BorderSide(color: AppColors.border),
        right: column == 0 && _data.columnCount > 1 ? const BorderSide(color: AppColors.borderRaised) : BorderSide.none,
      );

  Widget _headerCell(int column) {
    final active = _sortColumn == column;
    final label = _data.headerText(column);
    final color = active ? AppColors.cyan : AppColors.inkSub;
    return DecoratedBox(
      decoration: BoxDecoration(color: AppColors.menu, border: _cellBorder(column)),
      child: Semantics(
        button: true,
        label: 'Sort by $label',
        excludeSemantics: true,
        child: InkWell(
          onTap: () => _sort(column),
          child: Padding(
            padding: const EdgeInsets.symmetric(horizontal: _cellPadding),
            child: Row(
              mainAxisAlignment: _data.numeric[column] ? MainAxisAlignment.end : MainAxisAlignment.start,
              children: [
                Flexible(
                  child: Text(_layouts[column].label,
                      maxLines: 2, softWrap: false, overflow: TextOverflow.ellipsis, textAlign: _data.numeric[column] ? TextAlign.right : TextAlign.left, style: answerLabel.copyWith(color: color)),
                ),
                if (active) ...[
                  const SizedBox(width: 4),
                  Icon(_ascending ? Icons.arrow_upward : Icons.arrow_downward, size: 13, color: color),
                ],
              ],
            ),
          ),
        ),
      ),
    );
  }

  Widget _bodyCell(int row, int column) => Container(
        decoration: BoxDecoration(color: column == 0 ? _pinnedColor : AppColors.bg, border: _cellBorder(column)),
        padding: const EdgeInsets.symmetric(horizontal: _cellPadding),
        alignment: _data.numeric[column] ? Alignment.centerRight : Alignment.centerLeft,
        child: Text.rich(
          TextSpan(children: markdownInline(_data.rows[row][column]?.children ?? const [])),
          maxLines: 1,
          overflow: TextOverflow.ellipsis,
          style: column == 0 ? tableCellStyle(_data, column).copyWith(fontWeight: FontWeight.w600) : tableCellStyle(_data, column),
        ),
      );
}

/// The Cards / Table switch.
class _ViewSwitch extends StatelessWidget {
  const _ViewSwitch({required this.cards, required this.onChanged});

  final bool cards;
  final ValueChanged<bool> onChanged;

  @override
  Widget build(BuildContext context) => Container(
        padding: const EdgeInsets.all(3),
        decoration: BoxDecoration(color: AppColors.surface, borderRadius: BorderRadius.circular(10)),
        child: Row(
          mainAxisSize: MainAxisSize.min,
          children: [
            _segment('Cards', selected: cards, onTap: () => onChanged(true)),
            _segment('Table', selected: !cards, onTap: () => onChanged(false)),
          ],
        ),
      );

  Widget _segment(String label, {required bool selected, required VoidCallback onTap}) => Semantics(
        button: true,
        selected: selected,
        child: Material(
          color: selected ? AppColors.cyan : Colors.transparent,
          borderRadius: BorderRadius.circular(8),
          child: InkWell(
            onTap: onTap,
            borderRadius: BorderRadius.circular(8),
            child: ConstrainedBox(
              constraints: const BoxConstraints(minHeight: 38),
              child: Padding(
                padding: const EdgeInsets.symmetric(horizontal: 16),
                child: Center(
                  widthFactor: 1,
                  child: Text(label,
                      style: AppTextStyles.sectionTitle(color: selected ? AppColors.bg : AppColors.inkMid).copyWith(fontSize: 13)),
                ),
              ),
            ),
          ),
        ),
      );
}

class _CopyButton extends StatelessWidget {
  const _CopyButton({required this.label, required this.onPressed});

  final String label;
  final VoidCallback onPressed;

  @override
  Widget build(BuildContext context) => OutlinedButton(
        onPressed: onPressed,
        style: OutlinedButton.styleFrom(
          minimumSize: const Size(0, 40),
          padding: const EdgeInsets.symmetric(horizontal: 14),
          side: const BorderSide(color: AppColors.borderRaised),
          shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(10)),
        ),
        child: Text(label, style: AppTextStyles.microLabel(color: AppColors.inkMid).copyWith(letterSpacing: 1.2)),
      );
}
