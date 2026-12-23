import 'package:flutter/material.dart';
import 'package:google_fonts/google_fonts.dart';
import 'package:markdown/markdown.dart' as md;

import '../../core/theme/app_colors.dart';
import '../../core/theme/app_text_styles.dart';

/// Text styles shared by an assistant answer's paragraphs, tables and cards.
TextStyle get answerBody => AppTextStyles.body().copyWith(height: 1.45);
TextStyle get answerLabel => AppTextStyles.microLabel(color: AppColors.inkSub);
TextStyle get answerMono => GoogleFonts.ibmPlexMono(fontSize: 13.5, fontWeight: FontWeight.w500, color: AppColors.ink);

/// Bold, italics, code and line breaks as spans; anything else as its text.
List<InlineSpan> markdownInline(List<md.Node> nodes, {TextStyle? style}) => [
      for (final node in nodes)
        if (node is md.Element)
          switch (node.tag) {
            'strong' => TextSpan(
                children: markdownInline(node.children ?? const [],
                    style: (style ?? const TextStyle()).copyWith(fontWeight: FontWeight.w700, color: AppColors.ink))),
            'em' => TextSpan(children: markdownInline(node.children ?? const [], style: (style ?? const TextStyle()).copyWith(fontStyle: FontStyle.italic))),
            'code' => TextSpan(text: node.textContent, style: answerMono),
            'br' => const TextSpan(text: '\n'),
            _ => TextSpan(children: markdownInline(node.children ?? const [], style: style)),
          }
        else
          TextSpan(text: node.textContent, style: style),
    ];
