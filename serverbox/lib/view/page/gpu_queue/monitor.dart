import 'package:flutter/services.dart';
import 'package:material_ui/material_ui.dart';
import 'package:server_box/core/gpu_queue/monitor.dart';
import 'package:server_box/core/gpu_queue/presentation.dart';
import 'package:server_box/core/gpu_queue/protocol.dart';
import 'package:server_box/core/gpu_queue/session.dart';
import 'package:server_box/view/page/gpu_queue/resource.dart';
import 'package:server_box/view/page/gpu_queue/workspace.dart';

/// The task counts, each also the list's filter, and the live GPU usage.
class QueueSummaryBar extends StatelessWidget {
  const QueueSummaryBar({
    super.key,
    required this.tasks,
    required this.filter,
    required this.onFilter,
    required this.usage,
    required this.onMonitor,
  });

  final List<Map<String, dynamic>> tasks;
  final String filter;
  final ValueChanged<String> onFilter;
  final QueueGpuUsage usage;
  final VoidCallback onMonitor;

  static const counters = {
    'ready': '待你开始',
    'waiting': '执行队列',
    'running': '执行中',
    'failed': '需要处理',
  };

  @override
  Widget build(BuildContext context) => QueuePanel(
    child: LayoutBuilder(
      builder: (context, bounds) {
        final cells = [
          for (final entry in counters.entries)
            Expanded(
              child: _Counter(
                label: entry.value,
                count: tasks
                    .where((t) => QueuePresentation.matches(t, entry.key))
                    .length,
                attention: entry.key == 'failed',
                selected: filter == entry.key,
                onTap: () => onFilter(filter == entry.key ? 'all' : entry.key),
              ),
            ),
        ];
        final gpu = QueueUsageTile(usage: usage, onTap: onMonitor);
        return bounds.maxWidth >= 640
            ? IntrinsicHeight(
                child: Row(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  children: [
                    Expanded(flex: 5, child: Row(
                      crossAxisAlignment: CrossAxisAlignment.stretch,
                      children: cells,
                    )),
                    const VerticalDivider(width: 1),
                    Expanded(flex: 4, child: gpu),
                  ],
                ),
              )
            : Column(
                mainAxisSize: MainAxisSize.min,
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  IntrinsicHeight(
                    child: Row(
                      crossAxisAlignment: CrossAxisAlignment.stretch,
                      children: cells,
                    ),
                  ),
                  const Divider(),
                  gpu,
                ],
              );
      },
    ),
  );
}

class _Counter extends StatelessWidget {
  const _Counter({
    required this.label,
    required this.count,
    required this.attention,
    required this.selected,
    required this.onTap,
  });

  final String label;
  final int count;
  final bool attention, selected;
  final VoidCallback onTap;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context), colors = theme.colorScheme;
    return Semantics(
      button: true,
      selected: selected,
      label: '$label $count',
      excludeSemantics: true,
      onTap: onTap,
      child: Material(
        color: selected ? colors.primaryContainer : Colors.transparent,
        child: InkWell(
          onTap: onTap,
          child: Padding(
            padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 12),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              mainAxisAlignment: MainAxisAlignment.center,
              children: [
                FittedBox(
                  fit: BoxFit.scaleDown,
                  child: Text(label, style: theme.textTheme.bodySmall),
                ),
                const SizedBox(height: 2),
                Text(
                  '$count',
                  style: theme.textTheme.headlineSmall?.copyWith(
                    fontSize: 24,
                    height: 1.2,
                    color: count == 0
                        ? colors.onSurfaceVariant
                        : attention
                        ? colors.error
                        : colors.onSurface,
                  ),
                ),
              ],
            ),
          ),
        ),
      ),
    );
  }
}

/// Live usage across all sampled cards. Also used by the work overview.
class QueueUsageTile extends StatelessWidget {
  const QueueUsageTile({
    super.key,
    required this.usage,
    required this.onTap,
    this.tooltip = '打开 GPU 监控',
  });
  final QueueGpuUsage usage;
  final VoidCallback onTap;
  final String tooltip;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final utilization = usage.utilization;
    String gib(double value) => (value / 1024).toStringAsFixed(1);
    return Tooltip(
      message: tooltip,
      child: InkWell(
        onTap: onTap,
        child: Padding(
          padding: const EdgeInsets.fromLTRB(16, 12, 8, 12),
          child: Row(
            children: [
              Expanded(
                child: usage.count == 0
                    ? Column(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        mainAxisAlignment: MainAxisAlignment.center,
                        mainAxisSize: MainAxisSize.min,
                        children: [
                          Text('GPU', style: theme.textTheme.bodySmall),
                          const SizedBox(height: 4),
                          const Text(
                            '暂无实时采样',
                            style: TextStyle(fontSize: 14),
                          ),
                        ],
                      )
                    : Column(
                        mainAxisAlignment: MainAxisAlignment.center,
                        mainAxisSize: MainAxisSize.min,
                        children: [
                          QueueMeter(
                            label: '${usage.count} 张 GPU 利用率',
                            value: utilization == null
                                ? '—'
                                : '${utilization.round()}%',
                            fraction: utilization == null
                                ? null
                                : utilization / 100,
                          ),
                          const SizedBox(height: 8),
                          QueueMeter(
                            label: '显存',
                            value: usage.usedMb == null
                                ? '—'
                                : '${gib(usage.usedMb!)} / ${gib(usage.totalMb!)} GiB',
                            fraction: usage.memoryFraction,
                          ),
                        ],
                      ),
              ),
              const SizedBox(width: 4),
              Icon(
                Icons.chevron_right,
                size: 18,
                color: theme.colorScheme.onSurfaceVariant,
              ),
            ],
          ),
        ),
      ),
    );
  }
}

/// Authorization or scheduler trouble that no single task can explain.
class QueueServiceNotice extends StatelessWidget {
  const QueueServiceNotice({super.key, required this.heartbeat});
  final Object? heartbeat;
  static const command = 'gpuq auth';

  @override
  Widget build(BuildContext context) {
    final notice = QueuePresentation.serviceNotice(heartbeat);
    if (notice == null) return const SizedBox.shrink();
    final theme = Theme.of(context), colors = theme.colorScheme;
    return Padding(
      padding: const EdgeInsets.fromLTRB(24, 12, 24, 0),
      child: Semantics(
        liveRegion: true,
        child: QueuePanel(
          child: Padding(
            padding: const EdgeInsets.fromLTRB(16, 12, 8, 12),
            child: Row(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Padding(
                  padding: const EdgeInsets.only(top: 2),
                  child: Icon(
                    Icons.warning_amber_rounded,
                    size: 18,
                    color: colors.error,
                  ),
                ),
                const SizedBox(width: 12),
                Expanded(
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text(notice.title),
                      const SizedBox(height: 2),
                      SelectableText(
                        notice.auth
                            ? '${notice.detail}\n在个人 CPU 终端运行 $command，用任务所属成员本人的飞书账号授权。已有启动授权会保留，核验后自动继续。'
                            : notice.detail,
                        maxLines: notice.auth ? null : 3,
                        style: theme.textTheme.bodySmall,
                      ),
                    ],
                  ),
                ),
                if (notice.auth)
                  TextButton(
                    onPressed: () =>
                        Clipboard.setData(const ClipboardData(text: command)),
                    child: const Text('复制命令'),
                  ),
              ],
            ),
          ),
        ),
      ),
    );
  }
}

/// Instances, live ones first. Closed and unverified ones are kept apart so
/// that old allocations do not bury the card that is working.
class QueueMonitorPage extends StatelessWidget {
  const QueueMonitorPage({super.key, required this.queue, required this.onExport});
  final QueueSession queue;
  final Future<void> Function(Map<String, dynamic> data) onExport;

  @override
  Widget build(BuildContext context) => ListenableBuilder(
    listenable: queue,
    builder: (context, _) {
      final now = DateTime.now(), connected = queue.connected;
      final theme = Theme.of(context);
      final current = <Map<String, dynamic>>[], past = <Map<String, dynamic>>[];
      for (final resource in queue.resources) {
        (const {'online', 'ready', 'pending'}.contains(resource['status'])
                ? current
                : past)
            .add(resource);
      }
      int rank(Map<String, dynamic> r) =>
          QueueTarget.fresh(r, now, connected: connected) ? 0 : 1;
      current.sort((a, b) => rank(a).compareTo(rank(b)));
      final policy = queue.heartbeat?['resource_policy'];
      Widget card(Map<String, dynamic> resource) => Padding(
        padding: const EdgeInsets.only(bottom: 12),
        child: QueuePanel(
          child: QueueResourceView(
            resource: resource,
            connected: connected,
            samples: queue.history.of(resource['id']),
          ),
        ),
      );
      return Scaffold(
        appBar: AppBar(
          title: const Text('GPU 监控'),
          actions: [
            TextButton.icon(
              onPressed: queue.resources.isEmpty
                  ? null
                  : () => onExport(
                      queue.history.export(
                        queue.resources,
                        DateTime.now(),
                        connected: connected,
                      ),
                    ),
              icon: const Icon(Icons.ios_share, size: 16),
              label: const Text('导出 JSON'),
            ),
            const SizedBox(width: 16),
          ],
        ),
        body: Center(
          child: ConstrainedBox(
            constraints: const BoxConstraints(maxWidth: 960),
            child: ListView(
              padding: const EdgeInsets.fromLTRB(24, 8, 24, 24),
              children: [
                if (!connected)
                  const Padding(
                    padding: EdgeInsets.only(bottom: 12),
                    child: Text('任务服务连接已断开，以下内容不是实时状态。'),
                  ),
                if (current.isEmpty)
                  Padding(
                    padding: const EdgeInsets.symmetric(vertical: 40),
                    child: Column(
                      children: [
                        Text('当前没有可用实例', style: theme.textTheme.headlineSmall),
                        const SizedBox(height: 8),
                        Text(
                          '点击开始任务后，才会复用或申请 GPU。',
                          style: theme.textTheme.bodySmall,
                        ),
                      ],
                    ),
                  ),
                for (final resource in current) card(resource),
                if (past.isNotEmpty)
                  QueuePanel(
                    child: ExpansionTile(
                      shape: const Border(),
                      title: Text('已关闭与待核查实例（${past.length}）',
                        style: const TextStyle(fontSize: 14)),
                      children: [
                        for (final resource in past) ...[
                          const Divider(),
                          QueueResourceView(
                            resource: resource,
                            connected: connected,
                          ),
                        ],
                      ],
                    ),
                  ),
                const SizedBox(height: 16),
                Text(
                  [
                    '趋势只包含本次连接期间最近 30 分钟的采样，超过 3 分钟的读数不作为实时显示。',
                    '设备互不重叠且满足显存与负载条件时，最多并行 2 个 GPU 任务。',
                    if (policy is Map && policy['release_when_queue_idle'] == true)
                      '已保存队列空闲后释放的偏好；平台没有成员释放接口，是否释放以平台回执为准。',
                  ].join('\n'),
                  style: theme.textTheme.bodySmall,
                ),
              ],
            ),
          ),
        ),
      );
    },
  );
}
