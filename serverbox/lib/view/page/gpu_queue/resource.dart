import 'dart:convert';

import 'package:material_ui/material_ui.dart';
import 'package:server_box/core/gpu_queue/monitor.dart';
import 'package:server_box/core/gpu_queue/presentation.dart';
import 'package:server_box/core/gpu_queue/protocol.dart';

/// A labelled reading with a thin bar. Without a value there is no bar, since
/// an empty one would read as zero.
class QueueMeter extends StatelessWidget {
  const QueueMeter({
    super.key,
    required this.label,
    required this.value,
    this.fraction,
  });
  final String label, value;
  final double? fraction;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context), colors = theme.colorScheme;
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      mainAxisSize: MainAxisSize.min,
      children: [
        Row(
          children: [
            Expanded(
              child: Text(
                label,
                maxLines: 1,
                overflow: TextOverflow.ellipsis,
                style: theme.textTheme.bodySmall,
              ),
            ),
            const SizedBox(width: 8),
            Text(value, style: const TextStyle(fontSize: 12)),
          ],
        ),
        const SizedBox(height: 4),
        SizedBox(
          height: 4,
          child: fraction == null
              ? null
              : ExcludeSemantics(
                  child: LinearProgressIndicator(
                    value: fraction!.clamp(0, 1),
                    minHeight: 4,
                    borderRadius: BorderRadius.circular(2),
                    color: colors.primary,
                    backgroundColor: colors.outlineVariant,
                  ),
                ),
        ),
      ],
    );
  }
}

/// Utilization over the last 30 minutes, placed at its real sampling times.
class QueueUsageTrend extends StatefulWidget {
  const QueueUsageTrend({super.key, required this.samples, required this.now});
  final List<QueueUsageSample> samples;
  final DateTime now;

  @override
  State<QueueUsageTrend> createState() => _QueueUsageTrendState();
}

class _QueueUsageTrendState extends State<QueueUsageTrend> {
  double? _pointer;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context), colors = theme.colorScheme;
    final samples = widget.samples;
    if (samples.length < 2) {
      return Text('趋势需要至少两次有效采样。', style: theme.textTheme.bodySmall);
    }
    final end = widget.now.millisecondsSinceEpoch / 1000;
    final span = QueueMonitorHistory.window.inSeconds;
    double x(QueueUsageSample sample) =>
        ((sample.at - end + span) / span).clamp(0, 1).toDouble();
    final pointer = _pointer;
    final shown = pointer == null
        ? samples.last
        : samples.reduce(
            (a, b) => (x(a) - pointer).abs() <= (x(b) - pointer).abs() ? a : b,
          );
    final ago = ((end - shown.at) / 60).round();
    final reading =
        '${shown.utilization.round()}% · ${ago <= 0 ? '刚刚' : '$ago 分钟前'}';
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        Row(
          children: [
            Expanded(
              child: Text('平均利用率趋势', style: theme.textTheme.bodySmall),
            ),
            Text(reading, style: const TextStyle(fontSize: 12)),
          ],
        ),
        const SizedBox(height: 8),
        Semantics(
          label: 'GPU 平均利用率，最近 30 分钟，$reading',
          child: LayoutBuilder(
            builder: (context, bounds) {
              void point(Offset at) =>
                  setState(() => _pointer = at.dx / bounds.maxWidth);
              return MouseRegion(
                onHover: (event) => point(event.localPosition),
                onExit: (_) => setState(() => _pointer = null),
                child: GestureDetector(
                  onTapDown: (event) => point(event.localPosition),
                  child: CustomPaint(
                    size: Size(bounds.maxWidth, 72),
                    painter: _TrendPainter(
                      points: [
                        for (final sample in samples)
                          Offset(x(sample), 1 - sample.utilization / 100),
                      ],
                      marker: samples.indexOf(shown),
                      crosshair: pointer != null,
                      line: colors.primary,
                      grid: colors.outlineVariant,
                      surface: colors.surfaceContainerLow,
                    ),
                  ),
                ),
              );
            },
          ),
        ),
        const SizedBox(height: 4),
        Row(
          mainAxisAlignment: MainAxisAlignment.spaceBetween,
          children: [
            Text('30 分钟前', style: theme.textTheme.bodySmall),
            Text('0–100%', style: theme.textTheme.bodySmall),
            Text('现在', style: theme.textTheme.bodySmall),
          ],
        ),
      ],
    );
  }
}

class _TrendPainter extends CustomPainter {
  const _TrendPainter({
    required this.points,
    required this.marker,
    required this.crosshair,
    required this.line,
    required this.grid,
    required this.surface,
  });
  final List<Offset> points;
  final int marker;
  final bool crosshair;
  final Color line, grid, surface;

  @override
  void paint(Canvas canvas, Size size) {
    // Keep markers and the 2px line inside the box at 0%, 100% and "now".
    const inset = 6.0;
    final area = Rect.fromLTRB(
      inset,
      inset,
      size.width - inset,
      size.height - inset,
    );
    Offset place(Offset p) =>
        Offset(area.left + p.dx * area.width, area.top + p.dy * area.height);
    final rule = Paint()
      ..color = grid
      ..strokeWidth = 1;
    for (final level in [0.0, 0.5, 1.0]) {
      final y = area.top + level * area.height;
      canvas.drawLine(Offset(0, y), Offset(size.width, y), rule);
    }
    final path = Path()..addPolygon(points.map(place).toList(), false);
    canvas.drawPath(
      path,
      Paint()
        ..color = line
        ..style = PaintingStyle.stroke
        ..strokeWidth = 2
        ..strokeJoin = StrokeJoin.round
        ..strokeCap = StrokeCap.round,
    );
    final at = place(points[marker]);
    if (crosshair) {
      canvas.drawLine(Offset(at.dx, 0), Offset(at.dx, size.height), rule);
    }
    canvas
      ..drawCircle(at, 6, Paint()..color = surface)
      ..drawCircle(at, 4, Paint()..color = line);
  }

  // Positions move with the clock, so every rebuild repaints.
  @override
  bool shouldRepaint(_TrendPainter oldDelegate) => true;
}

/// Shared by the monitor and task detail; JSON is available only on request.
class QueueResourceView extends StatelessWidget {
  const QueueResourceView({
    super.key,
    required this.resource,
    required this.connected,
    this.samples,
  });
  final Map<String, dynamic> resource;
  final bool connected;

  /// Null where a trend has no place, such as the task detail.
  final List<QueueUsageSample>? samples;

  @override
  Widget build(BuildContext context) {
    final now = DateTime.now();
    final theme = Theme.of(context), small = theme.textTheme.bodySmall;
    final fresh = QueueTarget.fresh(resource, now, connected: connected);
    final gpus = QueuePresentation.gpus(resource, now, connected: connected);
    final type = resource['type'];
    return Padding(
      padding: const EdgeInsets.all(16),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Padding(
                padding: const EdgeInsets.only(top: 3),
                child: Icon(
                  fresh ? Icons.sensors : Icons.sensors_off,
                  size: 16,
                  color: fresh
                      ? theme.colorScheme.secondary
                      : theme.colorScheme.onSurfaceVariant,
                ),
              ),
              const SizedBox(width: 8),
              Expanded(child: Text(fresh ? '实时采样' : '上次采样 · 非实时')),
              const SizedBox(width: 8),
              Tooltip(
                message: QueuePresentation.sampleAbsolute(resource),
                child: Text(
                  QueuePresentation.sampleAge(resource, now),
                  style: small,
                ),
              ),
            ],
          ),
          const SizedBox(height: 4),
          SelectableText(
            [
              if (type is String && type.isNotEmpty) type,
              '${resource['id']}',
            ].join(' · '),
            style: small,
          ),
          if (!fresh)
            Text(
              connected
                  ? QueuePresentation.resourceStatus(resource)
                  : '任务服务连接已断开',
              style: small,
            ),
          Text('归属：${QueuePresentation.resourceOwnership(resource)}', style: small),
          if (QueuePresentation.resourceRelease(resource) case final release?)
            Text('释放：$release', style: small),
          if (gpus.isEmpty) ...[
            const SizedBox(height: 8),
            Text('尚无 GPU 采样', style: small),
          ],
          for (final gpu in gpus) ...[
            const SizedBox(height: 16),
            Row(
              children: [
                Expanded(
                  child: Text(gpu.title, style: const TextStyle(fontSize: 13)),
                ),
                const SizedBox(width: 8),
                Text('温度 ${gpu.temperature}', style: small),
              ],
            ),
            if (gpu.fresh) ...[
              const SizedBox(height: 8),
              LayoutBuilder(
                builder: (context, bounds) {
                  final meters = [
                    QueueMeter(
                      label: '利用率',
                      value: gpu.utilization,
                      fraction: gpu.utilizationPercent == null
                          ? null
                          : gpu.utilizationPercent! / 100,
                    ),
                    QueueMeter(
                      label: '显存已用 / 总量',
                      value: gpu.memory,
                      fraction: gpu.memoryFraction,
                    ),
                  ];
                  return bounds.maxWidth >= 520
                      ? Row(
                          children: [
                            Expanded(child: meters[0]),
                            const SizedBox(width: 24),
                            Expanded(child: meters[1]),
                          ],
                        )
                      : Column(
                          children: [
                            meters[0],
                            const SizedBox(height: 8),
                            meters[1],
                          ],
                        );
                },
              ),
            ],
          ],
          if (samples case final samples? when fresh) ...[
            const SizedBox(height: 20),
            QueueUsageTrend(samples: samples, now: now),
          ],
          const SizedBox(height: 8),
          TextButton(
            onPressed: () => showDialog<void>(
              context: context,
              builder: (context) => AlertDialog(
                title: const Text('采样诊断 · 原始数据'),
                content: SingleChildScrollView(
                  child: SelectableText(
                    '采样时间：${QueuePresentation.sampleAbsolute(resource)}\n'
                    '${const JsonEncoder.withIndent('  ').convert(resource)}',
                  ),
                ),
                actions: [
                  TextButton(
                    onPressed: () => Navigator.pop(context),
                    child: const Text('关闭'),
                  ),
                ],
              ),
            ),
            child: const Text('查看采样时间 / 诊断数据'),
          ),
        ],
      ),
    );
  }
}
