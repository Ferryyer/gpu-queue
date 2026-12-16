import 'package:server_box/core/gpu_queue/presentation.dart';
import 'package:server_box/core/gpu_queue/protocol.dart';

typedef QueueUsageSample = ({double at, double utilization});

/// Usage of every card with a live reading. A metric that any of these cards
/// is missing stays null, so a partial average is never shown as the total.
class QueueGpuUsage {
  const QueueGpuUsage({
    required this.count,
    this.utilization,
    this.usedMb,
    this.totalMb,
  });

  factory QueueGpuUsage.of(
    Iterable<Map<String, dynamic>> resources,
    DateTime now, {
    required bool connected,
  }) {
    final cards = [
      for (final resource in resources)
        if (QueueTarget.fresh(resource, now, connected: connected))
          ...QueuePresentation.gpus(resource, now, connected: connected),
    ];
    final memory =
        cards.isNotEmpty && cards.every((card) => card.memoryFraction != null);
    return QueueGpuUsage(
      count: cards.length,
      utilization: average(cards),
      usedMb: memory ? cards.fold<double>(0, (sum, c) => sum + c.usedMb!) : null,
      totalMb: memory
          ? cards.fold<double>(0, (sum, c) => sum + c.totalMb!)
          : null,
    );
  }

  final int count;
  final double? utilization, usedMb, totalMb;

  double? get memoryFraction =>
      usedMb == null || totalMb == null ? null : usedMb! / totalMb!;

  static double? average(List<QueueGpuReading> cards) =>
      cards.isEmpty || cards.any((card) => card.utilizationPercent == null)
      ? null
      : cards.fold<double>(0, (sum, c) => sum + c.utilizationPercent!) /
            cards.length;
}

/// Utilization seen while the app is connected, keyed by the sampling time so
/// that polling the same reading twice never adds a point.
class QueueMonitorHistory {
  static const window = Duration(minutes: 30);
  static const _limit = 120;
  final _samples = <String, List<QueueUsageSample>>{};

  List<QueueUsageSample> of(Object? id) =>
      List.unmodifiable(_samples[id] ?? const <QueueUsageSample>[]);

  void clear() => _samples.clear();

  void update(
    Iterable<Map<String, dynamic>> resources,
    DateTime now, {
    required bool connected,
  }) {
    final seconds = now.millisecondsSinceEpoch / 1000;
    final active = <String>{};
    for (final resource in resources) {
      final id = resource['id'];
      if (id is! String) continue;
      active.add(id);
      final samples = [
        for (final sample in _samples[id] ?? const <QueueUsageSample>[])
          if (seconds - sample.at < window.inSeconds) sample,
      ];
      final at = resource['telemetry']?['at'];
      if (at is num &&
          QueueTarget.fresh(resource, now, connected: connected) &&
          !samples.any((sample) => sample.at == at)) {
        final value = QueueGpuUsage.average(
          QueuePresentation.gpus(resource, now, connected: connected),
        );
        if (value != null) {
          samples.add((at: at.toDouble(), utilization: value));
        }
      }
      samples.sort((a, b) => a.at.compareTo(b.at));
      _samples[id] = samples.length > _limit
          ? samples.sublist(samples.length - _limit)
          : samples;
    }
    _samples.removeWhere((id, _) => !active.contains(id));
  }

  /// Stale readings are exported as null, exactly as they are displayed.
  Map<String, dynamic> export(
    Iterable<Map<String, dynamic>> resources,
    DateTime now, {
    required bool connected,
  }) => {
    'schema': 1,
    'exportedAt': now.toUtc().toIso8601String(),
    'historyScope': 'current-session-last-30-minutes',
    'resources': [
      for (final resource in resources)
        {
          'id': resource['id'],
          'status': resource['status'],
          'host': resource['telemetry']?['host'],
          'at': resource['telemetry']?['at'],
          'fresh': QueueTarget.fresh(resource, now, connected: connected),
          'ownership': QueuePresentation.resourceOwnership(resource),
          'release': QueuePresentation.resourceRelease(resource),
          'gpus': [
            for (final gpu in QueuePresentation.gpus(
              resource,
              now,
              connected: connected,
            ))
              {
                'index': gpu.index,
                'name': gpu.name,
                'utilization': gpu.utilizationPercent,
                'used_mb': gpu.usedMb,
                'total_mb': gpu.totalMb,
                'temperature_c': gpu.temperatureC,
              },
          ],
          'history': [
            for (final sample in of(resource['id']))
              {'at': sample.at, 'value': sample.utilization},
          ],
        },
    ],
  };
}
