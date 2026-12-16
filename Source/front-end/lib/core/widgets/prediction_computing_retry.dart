import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../theme/app_colors.dart';
import '../theme/app_text_styles.dart';
import 'prediction_retry_backoff.dart';

/// Shown in place of a prediction while predict-read's cache is cold (see
/// PredictionComputingException) -- the compute was already triggered
/// server-side on the request that surfaced this, so all this does is
/// wait `retryAfterSeconds` then call invalidatePrediction to pick up the
/// now-cached result. Reschedules on every rebuild (didUpdateWidget), not
/// just once in initState, so it keeps counting down from a fresh
/// PredictionComputingException if the compute is still running when a
/// retry lands. Doesn't re-trigger the compute itself on each retry -- a
/// single miss only ever starts one background compute server-side, so
/// repeated retries here are just re-reading the same in-progress cache
/// entry until it resolves.
///
/// Retries back off per game (prediction_retry_backoff.dart).
///
/// Shared across all 6 sports -- invalidatePrediction is the one thing
/// that varies, same reasoning as prediction_freshness_badge.dart's own.
class PredictionComputingRetry extends ConsumerStatefulWidget {
  const PredictionComputingRetry({
    super.key,
    required this.sport,
    required this.eventId,
    required this.retryAfterSeconds,
    required this.invalidatePrediction,
    this.compact = false,
  });

  final String sport;
  final String eventId;
  final int retryAfterSeconds;
  // Compact renders inline (game_row.dart's list card, one prediction
  // slot among several rows) -- non-compact takes a full centered block
  // (event_detail_page.dart, the only thing on that part of the page).
  final bool compact;
  final void Function(WidgetRef ref, String sport, String eventId) invalidatePrediction;

  @override
  ConsumerState<PredictionComputingRetry> createState() => _PredictionComputingRetryState();
}

class _PredictionComputingRetryState extends ConsumerState<PredictionComputingRetry> {
  Timer? _retryTimer;

  @override
  void initState() {
    super.initState();
    _scheduleRetry();
  }

  @override
  void didUpdateWidget(covariant PredictionComputingRetry oldWidget) {
    super.didUpdateWidget(oldWidget);
    _scheduleRetry();
  }

  void _scheduleRetry() {
    _retryTimer?.cancel();
    _retryTimer = Timer(predictionRetryDelay(widget.sport, widget.eventId, widget.retryAfterSeconds), () {
      if (!mounted) return;
      countPredictionRetry(widget.sport, widget.eventId);
      widget.invalidatePrediction(ref, widget.sport, widget.eventId);
    });
  }

  @override
  void dispose() {
    _retryTimer?.cancel();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final spinner = SizedBox(
      width: widget.compact ? 14 : 18,
      height: widget.compact ? 14 : 18,
      child: const CircularProgressIndicator(strokeWidth: 2),
    );
    final label = Text(
      'Computing prediction...',
      style: widget.compact
          ? AppTextStyles.body(color: AppColors.inkMute)
          : AppTextStyles.body(color: AppColors.inkSub),
    );

    if (widget.compact) {
      return Row(
        mainAxisSize: MainAxisSize.min,
        children: [
          spinner,
          const SizedBox(width: 8),
          Flexible(child: DefaultTextStyle.merge(maxLines: 1, overflow: TextOverflow.ellipsis, child: label)),
        ],
      );
    }
    return Center(
      child: Column(
        mainAxisSize: MainAxisSize.min,
        children: [spinner, const SizedBox(height: 12), label],
      ),
    );
  }
}
