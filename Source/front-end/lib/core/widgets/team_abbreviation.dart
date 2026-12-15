import 'package:flutter/material.dart';

import '../../static/nfl_team_colors.dart';
import '../theme/app_colors.dart';
import '../theme/app_text_styles.dart';

/// A team's abbreviation that shows the full team/school name on hover
/// (web) or long-press (mobile).
class TeamAbbreviation extends StatelessWidget {
  const TeamAbbreviation(this.team, {super.key, this.style, this.maxLines, this.overflow});

  final NflTeam team;
  final TextStyle? style;
  final int? maxLines;
  final TextOverflow? overflow;

  @override
  Widget build(BuildContext context) {
    final text = Text(team.abbreviation, style: style, maxLines: maxLines, overflow: overflow);
    final name = team.name?.trim();
    if (name == null || name.isEmpty || name == team.abbreviation) return text;
    return Tooltip(
      message: name,
      waitDuration: const Duration(milliseconds: 300),
      decoration: BoxDecoration(
        color: AppColors.menu,
        borderRadius: BorderRadius.circular(8),
        border: Border.all(color: AppColors.borderRaised),
      ),
      textStyle: AppTextStyles.body(color: AppColors.ink),
      child: text,
    );
  }
}
