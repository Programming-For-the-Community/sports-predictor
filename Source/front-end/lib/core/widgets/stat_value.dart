/// Stats credited in halves -- two players who share a sack each get half.
const _halfStatKeys = {'defensive_sacks'};

/// A player stat for display, predicted or actual: sacks to the nearest half
/// ("0.5", "2"), every other stat to the nearest whole number.
String statValueText(String statKey, double value) {
  if (_halfStatKeys.contains(statKey)) {
    final halves = (value * 2).round() / 2;
    return halves == halves.roundToDouble() ? halves.toStringAsFixed(0) : halves.toStringAsFixed(1);
  }
  return value.toStringAsFixed(0);
}

/// Basketball counts so small that whole numbers would hide the model's
/// differences between players.
const _tenthsStatKeys = {'three_pointers_made', 'steals', 'blocks'};

/// One game's predicted value, or its gap from the actual: one decimal for
/// the small basketball counts, otherwise as statValueText.
String modelValueText(String statKey, double value) =>
    _tenthsStatKeys.contains(statKey) ? value.toStringAsFixed(1) : statValueText(statKey, value);

/// Touchdown stats, which show a whole number plus TdDots -- passing gets two
/// dots, rushing and receiving one.
const _touchdownDotSlots = {'passing_touchdowns': 2, 'rushing_touchdowns': 1, 'receiving_touchdowns': 1, 'goals': 1};

/// How many dots a stat's prediction gets, or null for a stat without dots.
int? tdDotSlots(String statKey) => _touchdownDotSlots[statKey];

/// What a dotted stat counts, for TdDots' tooltip.
String tdDotUnit(String statKey) => statKey == 'goals' ? 'G' : 'TD';
