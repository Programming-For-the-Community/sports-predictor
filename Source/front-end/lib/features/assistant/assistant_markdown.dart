import 'package:flutter/material.dart';
import 'package:markdown/markdown.dart' as md;

import '../../core/theme/app_colors.dart';
import 'assistant_inline.dart';
import 'assistant_table_data.dart';
import 'assistant_table_preview.dart';

/// An assistant answer's Markdown: paragraphs, bold and italics, lists,
/// headings (as small section labels) and tables. A table shows whole when it
/// fits the card, else its leading columns and rows with a button that opens
/// it all; an answer read from prediction lookups shows a table of several
/// predictions as cards. Anything else renders as its plain text.
class AssistantMarkdown extends StatelessWidget {
  const AssistantMarkdown(this.text, {super.key, this.fromPredictions = false});

  final String text;

  /// The answer was read from prediction lookups ([predictionTools]).
  final bool fromPredictions;

  @override
  Widget build(BuildContext context) {
    final nodes = md.Document(extensionSet: md.ExtensionSet.gitHubFlavored, encodeHtml: false).parseLines(text.split('\n'));
    final blocks = [for (var i = 0; i < nodes.length; i++) _block(nodes[i], i > 0 ? nodes[i - 1] : null)];
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        for (var i = 0; i < blocks.length; i++) ...[if (i > 0) const SizedBox(height: 12), blocks[i]],
      ],
    );
  }

  Widget _block(md.Node node, md.Node? previous) {
    if (node is! md.Element) return Text(node.textContent, style: answerBody);
    return switch (node.tag) {
      'h1' || 'h2' || 'h3' || 'h4' || 'h5' || 'h6' => Text(node.textContent.toUpperCase(), style: answerLabel),
      'ul' || 'ol' => _List(node),
      'table' => _table(node, previous),
      'hr' => const Divider(color: AppColors.border, height: 1),
      _ => Text.rich(TextSpan(children: markdownInline(node.children ?? const [])), style: answerBody),
    };
  }

  Widget _table(md.Element node, md.Node? previous) {
    final heading = previous is md.Element && RegExp(r'^h[1-6]$').hasMatch(previous.tag) ? previous.textContent.trim() : null;
    final data = AssistantTableData.parse(node, title: heading);
    return AssistantTablePreview(data, cards: showsAsCards(data, fromPredictions: fromPredictions));
  }
}

class _List extends StatelessWidget {
  const _List(this.list);

  final md.Element list;

  @override
  Widget build(BuildContext context) {
    final items = (list.children ?? const []).whereType<md.Element>().toList();
    final ordered = list.tag == 'ol';
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        for (var i = 0; i < items.length; i++)
          Padding(
            padding: const EdgeInsets.only(bottom: 4),
            child: Row(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                SizedBox(width: 20, child: Text(ordered ? '${i + 1}.' : '•', style: answerBody.copyWith(color: AppColors.inkSub))),
                Expanded(child: Text.rich(TextSpan(children: markdownInline(_itemContent(items[i]))), style: answerBody)),
              ],
            ),
          ),
      ],
    );
  }

  /// A loose list wraps each item in a paragraph; use what's inside it.
  static List<md.Node> _itemContent(md.Element item) {
    final children = item.children ?? const [];
    if (children.length == 1 && children.first is md.Element && (children.first as md.Element).tag == 'p') {
      return (children.first as md.Element).children ?? const [];
    }
    return children;
  }
}
