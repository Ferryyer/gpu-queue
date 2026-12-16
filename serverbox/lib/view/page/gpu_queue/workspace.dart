import 'package:fl_lib/fl_lib.dart' show SegmentedTab, SegmentedTabs;
import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart';
import 'package:material_ui/material_ui.dart';
import 'package:server_box/core/gpu_queue/presentation.dart';
import 'package:server_box/core/gpu_queue/protocol.dart';

class QueueWelcome extends StatelessWidget {
  const QueueWelcome({super.key, required this.hasServers, required this.onAdd, required this.onGuide});
  final bool hasServers;
  final VoidCallback onAdd, onGuide;
  @override
  Widget build(BuildContext context) => Center(
    child: SingleChildScrollView(
      padding: const EdgeInsets.all(24),
      child: ConstrainedBox(
        constraints: const BoxConstraints(maxWidth: 560),
        child: QueuePanel(child: Padding(
          padding: const EdgeInsets.all(24),
          child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
            const Icon(Icons.hub_outlined, size: 32),
            const SizedBox(height: 16),
            Text('接入你的计算工作台', style: Theme.of(context).textTheme.headlineSmall),
            const SizedBox(height: 12),
            const Text('使用公司分配给你的个人服务器账号。任务、日志和结果通过自己的 SSH 连接读取。'),
            const SizedBox(height: 20),
            Text('1 · ${hasServers ? '已有服务器：在右上角选择运行任务服务的 CPU 服务器' : '添加个人 CPU 服务器的 SSH 连接'}'),
            const SizedBox(height: 12),
            const Text('2 · 连接并检查个人任务服务；首次接入按员工指南安装'),
            const SizedBox(height: 12),
            const Text('3 · 让 Agent 准备任务，核对需求后由你点击开始'),
            const SizedBox(height: 20),
            Wrap(spacing: 12, runSpacing: 8, children: [
              FilledButton.icon(onPressed: onAdd, icon: const Icon(Icons.add), label: const Text('添加服务器')),
              OutlinedButton(onPressed: onGuide, child: const Text('员工接入指南')),
            ]),
            const SizedBox(height: 16),
            Text('首次使用需要管理员已开通个人账号，并由本人完成飞书授权。', style: Theme.of(context).textTheme.bodySmall),
          ]),
        )),
      ),
    ),
  );
}

class QueuePanel extends StatelessWidget {
  const QueuePanel({super.key, required this.child});
  final Widget child;
  @override
  Widget build(BuildContext context) => Material(
    color: Theme.of(context).colorScheme.surfaceContainerLow,
    clipBehavior: Clip.antiAlias,
    shape: RoundedRectangleBorder(
      borderRadius: BorderRadius.circular(8),
      side: BorderSide(color: Theme.of(context).colorScheme.outlineVariant),
    ),
    child: child,
  );
}

class QueueModeSwitch extends StatelessWidget {
  const QueueModeSwitch({
    super.key,
    required this.auto,
    required this.onChanged,
  });

  final bool auto;
  final ValueChanged<bool> onChanged;

  @override
  Widget build(BuildContext context) => SegmentedTabs<bool>(
    segments: const [
      SegmentedTab(value: false, label: '编辑模式', icon: Icons.edit_outlined),
      SegmentedTab(value: true, label: 'Auto 模式', icon: Icons.auto_mode),
    ],
    selected: auto,
    onSelected: (value) {
      if (value != auto) onChanged(value);
    },
  );
}

class QueueAutoNotice extends StatelessWidget {
  const QueueAutoNotice({super.key, required this.onEdit});

  final VoidCallback onEdit;

  @override
  Widget build(BuildContext context) => Padding(
    padding: const EdgeInsets.symmetric(horizontal: 24),
    child: Wrap(
      spacing: 8,
      crossAxisAlignment: WrapCrossAlignment.center,
      children: [
        const Text('Auto 模式已在服务器开启：准备好的任务会直接开始，关闭 app 或 Mac 也有效。'),
        TextButton(onPressed: onEdit, child: const Text('切回编辑模式')),
      ],
    ),
  );
}

/// Turning Auto mode on is the consent every later start rests on, so it says
/// what starts right away.
Future<bool?> confirmQueueAuto(BuildContext context, int ready) =>
    showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        title: const Text('开启自动同意？'),
        content: Text(
          '${ready == 0 ? '' : '现有 $ready 个准备好的任务会立即开始。\n'}'
          '之后 Agent 提交的任务准备好后也会直接开始，并按需复用或申请 GPU，不再逐个询问。\n'
          '允许自动续跑的任务，到达平台时限后也会从检查点继续。\n'
          '开关保存在服务器上并一直有效，关闭 app 或 Mac 也不影响，直到你切回编辑模式。',
        ),
        actions: [
          TextButton(
            onPressed: () => Navigator.pop(context, false),
            child: const Text('取消'),
          ),
          FilledButton(
            onPressed: () => Navigator.pop(context, true),
            child: const Text('开启'),
          ),
        ],
      ),
    );

Future<bool?> confirmQueueCleanup(BuildContext context, int count) =>
    showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        title: Text('清理 $count 条已结束历史？'),
        content: const Text('当前服务中已完成、已取消及已异常结案的任务记录将从列表移除。工作目录、日志与产物保留。'),
        actions: [
          TextButton(
            onPressed: () => Navigator.pop(context, false),
            child: const Text('取消'),
          ),
          FilledButton(
            onPressed: () => Navigator.pop(context, true),
            child: const Text('确认清理'),
          ),
        ],
      ),
    );

/// The page supplies the reorderable prefix in service order.
class QueueTaskList extends StatefulWidget {
  const QueueTaskList({
    super.key,
    required this.controller,
    required this.tasks,
    required this.buildRow,
    this.draggable = false,
    this.onMove,
  });

  final ScrollController controller;
  final List<Map<String, dynamic>> tasks;
  final Widget Function(BuildContext context, int index, Widget? handle)
  buildRow;
  final bool draggable;
  final void Function(String source, String target)? onMove;

  @override
  State<QueueTaskList> createState() => _QueueTaskListState();
}

class _QueueTaskListState extends State<QueueTaskList> {
  List<String> _dragIds = [];
  void Function(String, String)? _moveAtDragStart;
  Key? _reorderKey;

  @override
  void didUpdateWidget(QueueTaskList oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (_moveAtDragStart == null) return;
    final before = oldWidget.tasks.map((task) => task['id']).toList();
    final after = widget.tasks.map((task) => task['id']).toList();
    if (widget.onMove == null || !listEquals(before, after)) {
      // End the drag before a refreshed list can reparent the dragged row.
      _moveAtDragStart = null;
      _reorderKey = UniqueKey();
    }
  }

  List<String> get _visibleQueue => widget.tasks
      .takeWhile(QueueProtocol.canReorder)
      .map((task) => task['id'] as String)
      .toList();

  void _reorder(int from, int to) {
    final move = _moveAtDragStart ?? widget.onMove;
    final ids = _moveAtDragStart == null ? _visibleQueue : _dragIds;
    _moveAtDragStart = null;
    if (move == null ||
        widget.onMove == null ||
        !widget.draggable ||
        from >= ids.length ||
        !listEquals(_visibleQueue, ids)) {
      return;
    }
    final target = to.clamp(0, ids.length - 1);
    if (from != target) move(ids[from], ids[target]);
  }

  @override
  Widget build(BuildContext context) {
    final count = widget.onMove == null ? 0 : _visibleQueue.length;
    if (count < 2) {
      return ListView.builder(
        controller: widget.controller,
        itemCount: widget.tasks.length,
        itemBuilder: (context, index) => widget.buildRow(context, index, null),
      );
    }
    return ReorderableListView.builder(
      key: _reorderKey,
      scrollController: widget.controller,
      buildDefaultDragHandles: false,
      itemCount: widget.tasks.length,
      onReorderStart: (_) {
        _dragIds = _visibleQueue;
        _moveAtDragStart = widget.onMove;
      },
      onReorderItem: _reorder,
      itemBuilder: (context, index) {
        return widget.buildRow(
          context,
          index,
          index < count
              ? ReorderableDragStartListener(
                  index: index,
                  enabled: widget.draggable,
                  child: const Tooltip(
                    message: '拖动调整队列顺序',
                    child: SizedBox(
                      width: 30,
                      height: 40,
                      child: Icon(Icons.drag_handle, size: 18),
                    ),
                  ),
                )
              : null,
        );
      },
    );
  }
}

/// Names the rows below it. The first one stands where a table head would.
class QueueSectionHeader extends StatelessWidget {
  const QueueSectionHeader({super.key, required this.group, required this.count});
  final QueueTaskGroup group;
  final int count;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    return Semantics(
      header: true,
      child: Container(
        color: theme.colorScheme.surface,
        padding: const EdgeInsets.symmetric(horizontal: 19, vertical: 8),
        child: Row(
          children: [
            Text('${group.label} $count', style: const TextStyle(fontSize: 12)),
            const SizedBox(width: 12),
            Expanded(
              child: Text(
                group.caption,
                textAlign: TextAlign.right,
                maxLines: 1,
                overflow: TextOverflow.ellipsis,
                style: theme.textTheme.bodySmall,
              ),
            ),
          ],
        ),
      ),
    );
  }
}

/// The fixed flow of one task. Choosing a step opens its log.
class QueueStepList extends StatelessWidget {
  const QueueStepList({super.key, required this.task, required this.onStep});
  final Map<String, dynamic> task;
  final ValueChanged<int> onStep;

  static IconData iconFor(QueueStepState state) => switch (state) {
    QueueStepState.done => Icons.check_circle_outline,
    QueueStepState.current => Icons.play_circle_outline,
    QueueStepState.stopping || QueueStepState.stopped => Icons.stop_outlined,
    QueueStepState.failed || QueueStepState.interrupted => Icons.close,
    QueueStepState.unknown => Icons.help_outline,
    QueueStepState.skipped => Icons.remove,
    QueueStepState.pending => Icons.radio_button_unchecked,
  };

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context), colors = theme.colorScheme;
    final names = task['steps'] as List? ?? const [];
    if (names.isEmpty) return const SizedBox.shrink();
    final states = [
      for (var i = 0; i < names.length; i++) QueuePresentation.stepState(task, i),
    ];
    final done = states.where((state) => state == QueueStepState.done).length;
    Color tint(QueueStepState state) => switch (state) {
      QueueStepState.done => colors.secondary,
      QueueStepState.current => colors.primary,
      QueueStepState.failed || QueueStepState.interrupted => colors.error,
      _ => colors.onSurfaceVariant,
    };
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        Row(
          children: [
            Expanded(child: Text('执行步骤', style: theme.textTheme.titleMedium)),
            Text('$done / ${names.length} 已完成', style: theme.textTheme.bodySmall),
          ],
        ),
        const SizedBox(height: 4),
        for (final (index, state) in states.indexed)
          Tooltip(
            message: '查看这一步的日志',
            child: InkWell(
              borderRadius: BorderRadius.circular(7),
              onTap: () => onStep(index),
              child: Padding(
                padding: const EdgeInsets.symmetric(vertical: 8),
                child: Row(
                  children: [
                    Icon(iconFor(state), size: 18, color: tint(state)),
                    const SizedBox(width: 10),
                    Expanded(
                      child: Text(
                        '${names[index]}',
                        maxLines: 2,
                        overflow: TextOverflow.ellipsis,
                        style: const TextStyle(fontSize: 13),
                      ),
                    ),
                    const SizedBox(width: 8),
                    Text(
                      state.label,
                      style: theme.textTheme.bodySmall?.copyWith(
                        color: tint(state),
                      ),
                    ),
                  ],
                ),
              ),
            ),
          ),
      ],
    );
  }
}

class QueueStatusBadge extends StatelessWidget {
  const QueueStatusBadge({super.key, required this.task});
  final Map<String, dynamic> task;

  static IconData iconFor(Object? state) => switch (state) {
    'ready' => Icons.play_circle_outline,
    'queued' || 'waiting_gpu' => Icons.schedule,
    'checking_resources' => Icons.manage_search,
    'dispatching' => Icons.outbox_outlined,
    'starting' || 'running' => Icons.bolt,
    'stopping' || 'stopped' => Icons.stop_circle_outlined,
    'failed' || 'interrupted' => Icons.error_outline,
    'blocked' || 'execution_unknown' => Icons.warning_amber_rounded,
    'withdrawn' || 'cancelled' => Icons.cancel_outlined,
    'superseded' => Icons.history,
    'completed' => Icons.check_circle_outline,
    _ => Icons.help_outline,
  };

  @override
  Widget build(BuildContext context) {
    final colors = Theme.of(context).colorScheme;
    final failed = QueuePresentation.needsAttention(task);
    final closed = QueuePresentation.reviewClosed(task);
    final done = task['state'] == 'completed' || closed;
    final color = failed
        ? colors.error
        : done
        ? colors.secondary
        : colors.onSurfaceVariant;
    return Row(
      mainAxisSize: MainAxisSize.min,
      children: [
        Icon(
          closed ? Icons.check : iconFor(task['state']),
          size: 14,
          color: color,
        ),
        const SizedBox(width: 6),
        Flexible(
          child: Tooltip(
            message: QueuePresentation.taskLabel(task),
            child: Text(
              QueuePresentation.taskLabel(task),
              style: TextStyle(fontSize: 12, color: color),
              overflow: TextOverflow.ellipsis,
            ),
          ),
        ),
      ],
    );
  }
}

/// The same compact native row is used by the live list and render tests.
class QueueTaskRow extends StatelessWidget {
  const QueueTaskRow({
    super.key,
    required this.task,
    required this.selected,
    required this.onTap,
    this.action,
    this.dragHandle,
  });
  final Map<String, dynamic> task;
  final bool selected;
  final VoidCallback onTap;
  final Widget? action;
  final Widget? dragHandle;
  @override
  Widget build(BuildContext context) {
    final colors = Theme.of(context).colorScheme;
    final agent = task['agent'];
    final facts = [
      '${task['project'] ?? '未提供项目'}',
      if (agent is String && agent.isNotEmpty) agent,
      QueuePresentation.compactRequirements(task),
    ].join(' · ');
    return Material(
      color: selected ? colors.primaryContainer : colors.surfaceContainerLow,
      child: InkWell(
        onTap: onTap,
        child: Container(
          constraints: const BoxConstraints(minHeight: 64),
          padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 7),
          decoration: BoxDecoration(
            border: Border(
              left: BorderSide(
                color: selected ? colors.primary : Colors.transparent,
                width: 3,
              ),
              bottom: BorderSide(color: colors.outlineVariant),
            ),
          ),
          child: Row(
            children: [
              if (dragHandle case final handle?)
                Padding(
                  padding: const EdgeInsets.only(right: 8),
                  child: handle,
                ),
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    Tooltip(
                      message: '${task['name']}',
                      child: Text(
                        '${task['name']}',
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: const TextStyle(fontSize: 14),
                      ),
                    ),
                    LayoutBuilder(
                      builder: (context, bounds) {
                        final style = Theme.of(context).textTheme.bodySmall;
                        final updated = QueuePresentation.taskUpdated(task);
                        final scaler = MediaQuery.textScalerOf(context);
                        final measure = TextPainter(
                          text: TextSpan(text: updated, style: style),
                          textDirection: Directionality.of(context),
                          textScaler: scaler,
                        )..layout();
                        final inline =
                            bounds.maxWidth >=
                            measure.width + scaler.scale(80) + 12;
                        measure.dispose();
                        final metadata = Tooltip(
                          message:
                              facts,
                          child: Text(
                            facts,
                            maxLines: 1,
                            overflow: TextOverflow.ellipsis,
                            style: style,
                          ),
                        );
                        final time = Text(updated, style: style);
                        return inline
                            ? Row(
                                children: [
                                  Expanded(child: metadata),
                                  const SizedBox(width: 12),
                                  time,
                                ],
                              )
                            : Column(
                                crossAxisAlignment: CrossAxisAlignment.start,
                                children: [metadata, time],
                              );
                      },
                    ),
                    for (final evidence in [
                      QueuePresentation.phaseEvidence(task),
                      QueuePresentation.progressEvidence(task),
                    ].nonNulls)
                      Tooltip(
                        message: evidence,
                        child: Text(
                          evidence,
                          maxLines: 2,
                          overflow: TextOverflow.ellipsis,
                          style: Theme.of(context).textTheme.bodySmall,
                        ),
                      ),
                  ],
                ),
              ),
              const SizedBox(width: 12),
              SizedBox(
                width: 88,
                child: QueueStatusBadge(task: task),
              ),
              if (action != null) ...[const SizedBox(width: 12), action!],
            ],
          ),
        ),
      ),
    );
  }
}

/// Body and tabs retain their independent scroll positions across polling.
class QueueDetailPane extends StatelessWidget {
  const QueueDetailPane({
    super.key,
    required this.task,
    required this.tab,
    required this.onTab,
    required this.onClose,
    required this.child,
  });
  final Map<String, dynamic> task;
  final int tab;
  final ValueChanged<int> onTab;
  final VoidCallback onClose;
  final Widget child;
  @override
  Widget build(BuildContext context) => ColoredBox(
    color: Theme.of(context).colorScheme.surfaceContainerLow,
    child: Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        Padding(
          padding: const EdgeInsets.fromLTRB(24, 12, 12, 0),
          child: Row(
            children: [
              Expanded(
                child: Text(
                  '任务详情',
                  style: Theme.of(context).textTheme.bodySmall,
                ),
              ),
              IconButton(
                tooltip: '关闭详情',
                onPressed: onClose,
                icon: const Icon(Icons.close),
              ),
            ],
          ),
        ),
        Padding(
          padding: const EdgeInsets.symmetric(horizontal: 24),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              QueueStatusBadge(task: task),
              const SizedBox(height: 8),
              Text(
                '${task['name']}',
                maxLines: 3,
                overflow: TextOverflow.ellipsis,
                style: Theme.of(context).textTheme.titleLarge,
              ),
              const SizedBox(height: 4),
              Text(
                '${task['project'] ?? ''}',
                style: Theme.of(context).textTheme.bodySmall,
              ),
              const SizedBox(height: 12),
              Row(
                children: [
                  for (var i = 0; i < 3; i++)
                    Padding(
                      padding: const EdgeInsets.only(right: 16),
                      child: InkWell(
                        onTap: () => onTab(i),
                        child: Semantics(
                          selected: tab == i,
                          button: true,
                          child: Container(
                            padding: const EdgeInsets.symmetric(
                              vertical: 10,
                              horizontal: 3,
                            ),
                            decoration: BoxDecoration(
                              border: Border(
                                bottom: BorderSide(
                                  color: tab == i
                                      ? Theme.of(context).colorScheme.primary
                                      : Colors.transparent,
                                  width: 2,
                                ),
                              ),
                            ),
                            child: Text(
                              const ['概览', '日志', '结果'][i],
                              style: TextStyle(
                                fontSize: 13,
                                color: tab == i
                                    ? Theme.of(context).colorScheme.onSurface
                                    : Theme.of(
                                        context,
                                      ).colorScheme.onSurfaceVariant,
                              ),
                            ),
                          ),
                        ),
                      ),
                    ),
                ],
              ),
              const Divider(),
            ],
          ),
        ),
        Expanded(child: child),
      ],
    ),
  );
}

class QueueTaskOverview extends StatelessWidget {
  const QueueTaskOverview({
    super.key,
    required this.task,
    required this.card,
    required this.actions,
    required this.tasks,
    required this.onOpenTask,
    this.onStep,
    this.heartbeat,
    this.serverName,
    this.onBindServer,
    this.onMonitor,
    this.onTerminal,
    this.onDirectory,
    this.details = const [],
  });

  final Map<String, dynamic> task;
  final QueueTaskActionCardData card;
  final Map<QueueTaskAction, VoidCallback?> actions;
  final List<Map<String, dynamic>> tasks;
  final ValueChanged<Map<String, dynamic>> onOpenTask;
  final ValueChanged<int>? onStep;
  final Object? heartbeat;
  final String? serverName;
  final VoidCallback? onBindServer, onMonitor, onTerminal, onDirectory;
  final List<Widget> details;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final id = task['id'] as String;
    VoidCallback? openVersion(Object? versionId) {
      if (versionId == null || versionId == id) return null;
      final linked = tasks.where((item) => item['id'] == versionId).firstOrNull;
      return linked == null ? null : () => onOpenTask(linked);
    }

    final openPrevious = openVersion(task['previous_task_id']);
    final latest = task['latest_task_id'];
    final openLatest = latest == card.versionId ? null : openVersion(latest);
    final openCardVersion = openVersion(card.versionId);
    final instance = QueuePresentation.assignedInstance(task);
    final directory = QueueTarget.directory(task);
    final accessInfo = {
      'GPU 实例': ?instance,
      '服务器': ?serverName,
      '工作目录': ?directory,
    };
    final accessActions = {
      if (onBindServer case final bind? when instance != null)
        (serverName == null ? '关联服务器' : '更改服务器'): bind,
      if (onMonitor case final monitor? when serverName != null)
        '关联服务器监控': monitor,
      if (onTerminal case final terminal? when serverName != null)
        'SSH 终端': terminal,
      if (onDirectory case final open?
          when serverName != null && directory != null)
        '工作目录 / SFTP': open,
    };
    final description = (task['description'] as String?)?.trim();
    final checks = (task['checks'] as List? ?? []).whereType<String>().toList();
    final timeline = QueuePresentation.timeline(task);
    return ListView(
      padding: const EdgeInsets.all(24),
      children: [
        QueueTaskActionCard(
          data: card,
          actions: {
            ...actions,
            QueueTaskAction.latest: openCardVersion,
            QueueTaskAction.latestReady: openCardVersion,
          },
        ),
        for (final evidence in [
          QueuePresentation.resumeEvidence(task),
          QueuePresentation.phaseEvidence(task),
          QueuePresentation.progressEvidence(
            task,
            includeCounters: card.progress.isEmpty,
          ),
          QueuePresentation.queueReceipt(task, heartbeat),
          QueuePresentation.gpuHandoff(task),
        ].nonNulls)
          Padding(
            padding: const EdgeInsets.only(top: 8),
            child: Text(evidence, style: theme.textTheme.bodySmall),
          ),
        const SizedBox(height: 12),
        Align(
          alignment: Alignment.centerLeft,
          child: TextButton.icon(
            onPressed: () async {
              await Clipboard.setData(ClipboardData(text: id));
              if (context.mounted) {
                ScaffoldMessenger.of(context)
                    .showSnackBar(const SnackBar(content: Text('已复制完整任务 ID')));
              }
            },
            icon: const Icon(Icons.copy_outlined, size: 16),
            label: Text('任务号 ${QueuePresentation.shortTaskId(id)}'),
          ),
        ),
        if (description != null &&
            description.isNotEmpty &&
            description != task['name'])
          SelectableText(description, style: theme.textTheme.bodySmall),
        if (openPrevious != null || openLatest != null)
          Wrap(
            spacing: 8,
            children: [
              if (openPrevious != null)
                TextButton(
                  onPressed: openPrevious,
                  child: Text(
                    task['version_relation'] == 'retry' ? '原失败任务' : '上一版本',
                  ),
                ),
              if (openLatest != null)
                TextButton(onPressed: openLatest, child: const Text('最新版本')),
            ],
          ),
        if (onStep case final open?
            when (task['steps'] as List? ?? const []).isNotEmpty) ...[
          const SizedBox(height: 12),
          QueueStepList(task: task, onStep: open),
        ],
        const SizedBox(height: 12),
        Text('申请资源', style: theme.textTheme.titleMedium),
        const SizedBox(height: 6),
        Table(
          columnWidths: const {0: FlexColumnWidth(), 1: FlexColumnWidth(1.6)},
          children: [
            for (final spec in QueuePresentation.resourceSpecs(task).entries)
              TableRow(
                children: [
                  Padding(
                    padding: const EdgeInsets.only(right: 8, bottom: 4),
                    child: Text(spec.key, style: theme.textTheme.bodySmall),
                  ),
                  SelectableText(spec.value, style: theme.textTheme.bodySmall),
                ],
              ),
          ],
        ),
        if (accessInfo.isNotEmpty || accessActions.isNotEmpty) ...[
          const Divider(height: 24),
          for (final info in accessInfo.entries)
            SelectableText(
              '${info.key}：${info.value}',
              style: theme.textTheme.bodySmall,
            ),
          if (accessActions.isNotEmpty) ...[
            const SizedBox(height: 8),
            Wrap(
              spacing: 8,
              runSpacing: 4,
              children: [
                for (final action in accessActions.entries)
                  OutlinedButton(
                    onPressed: action.value,
                    child: Text(action.key),
                  ),
              ],
            ),
          ],
        ],
        ...details,
        if (checks.isNotEmpty) ...[
          const SizedBox(height: 12),
          ExpansionTile(
            key: PageStorageKey('$id:preflight'),
            dense: true,
            tilePadding: EdgeInsets.zero,
            expandedAlignment: Alignment.centerLeft,
            expandedCrossAxisAlignment: CrossAxisAlignment.start,
            leading: const Icon(Icons.check_circle_outline, size: 18),
            title: Text('启动前检查已通过（${checks.length} 项）'),
            children: [
              for (final check in checks)
                Padding(
                  padding: const EdgeInsets.only(left: 34, bottom: 6),
                  child: Text(check, style: theme.textTheme.bodySmall),
                ),
            ],
          ),
        ],
        if (timeline.isNotEmpty) ...[
          const SizedBox(height: 16),
          Text('生命周期时间线', style: theme.textTheme.titleMedium),
          const SizedBox(height: 8),
          for (final event in timeline)
            Padding(
              padding: const EdgeInsets.only(bottom: 10),
              child: Row(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Padding(
                    padding: const EdgeInsets.only(top: 6, right: 10),
                    child: Icon(
                      Icons.circle,
                      size: 6,
                      color: theme.colorScheme.outline,
                    ),
                  ),
                  Expanded(
                    child: SelectableText(
                      [
                        event.label,
                        if (event.at case final at?)
                          QueuePresentation.detailTime(at),
                        if (event.detail case final detail?
                            when detail.isNotEmpty)
                          detail,
                      ].join(' · '),
                      style: theme.textTheme.bodySmall,
                    ),
                  ),
                ],
              ),
            ),
        ],
      ],
    );
  }
}

class QueueTaskActionCard extends StatelessWidget {
  const QueueTaskActionCard({
    super.key,
    required this.data,
    required this.actions,
  });

  final QueueTaskActionCardData data;
  final Map<QueueTaskAction, VoidCallback?> actions;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final primary = data.versionId != null && actions[data.primary] == null
        ? null
        : data.primary;
    return Material(
      color: theme.colorScheme.surfaceContainerHighest,
      borderRadius: BorderRadius.circular(8),
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(data.conclusion, style: theme.textTheme.titleMedium),
            if (data.reason case final reason?) ...[
              const SizedBox(height: 6),
              Text(
                reason,
                maxLines: 4,
                overflow: TextOverflow.ellipsis,
                style: TextStyle(color: theme.colorScheme.error),
              ),
            ],
            for (final counter in data.progress) ...[
              const SizedBox(height: 8),
              Text(counter.label, style: theme.textTheme.bodySmall),
              if (counter.fraction case final fraction?)
                LinearProgressIndicator(
                  value: fraction,
                  semanticsLabel: counter.label,
                ),
            ],
            if (data.detail case final detail? when detail.isNotEmpty) ...[
              const SizedBox(height: 6),
              Text(detail, style: theme.textTheme.bodySmall),
            ],
            if (primary != null || data.secondary.isNotEmpty) ...[
              const SizedBox(height: 8),
              Wrap(
                spacing: 8,
                runSpacing: 4,
                crossAxisAlignment: WrapCrossAlignment.center,
                children: [
                  if (primary != null)
                    FilledButton(
                      onPressed: actions[primary],
                      child: Text(primary.label),
                    ),
                  for (final action in data.secondary)
                    switch (action) {
                      QueueTaskAction.moveUp ||
                      QueueTaskAction.moveDown => IconButton(
                        tooltip: action.label,
                        onPressed: actions[action],
                        icon: Icon(
                          action == QueueTaskAction.moveUp
                              ? Icons.arrow_upward
                              : Icons.arrow_downward,
                        ),
                      ),
                      _ => TextButton(
                        onPressed: actions[action],
                        style:
                            action == QueueTaskAction.stop ||
                                action == QueueTaskAction.deleteRecord
                            ? TextButton.styleFrom(
                                foregroundColor: theme.colorScheme.error,
                              )
                            : null,
                        child: Text(action.label),
                      ),
                    },
                ],
              ),
            ],
          ],
        ),
      ),
    );
  }
}

const queueMonospace = TextStyle(
  fontFamily: 'Menlo',
  fontFamilyFallback: ['Noto Sans Mono', 'monospace'],
  fontSize: 12,
  height: 19 / 12,
);

/// Follows new output while at the end. Once the reader scrolls up, the place
/// they are reading stays put, even if the service drops those lines.
class QueueLogView extends StatefulWidget {
  const QueueLogView({super.key, required this.label, required this.text});
  final String label, text;

  @override
  State<QueueLogView> createState() => _QueueLogViewState();
}

class _QueueLogViewState extends State<QueueLogView> {
  final _scroll = ScrollController();
  late String _shown = widget.text;

  bool get _held => _shown != widget.text;

  @override
  void initState() {
    super.initState();
    _jump();
  }

  @override
  void didUpdateWidget(QueueLogView oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (widget.text == _shown) return;
    final reading =
        _scroll.hasClients &&
        _scroll.position.maxScrollExtent - _scroll.offset > 1;
    // Never keep an offset into text that it was not measured on.
    if (reading && !widget.text.startsWith(_shown)) return;
    _shown = widget.text;
    if (!reading) _jump();
  }

  @override
  void dispose() {
    _scroll.dispose();
    super.dispose();
  }

  void _jump() => WidgetsBinding.instance.addPostFrameCallback((_) {
    if (mounted && _scroll.hasClients) {
      _scroll.jumpTo(_scroll.position.maxScrollExtent);
    }
  });

  @override
  Widget build(BuildContext context) => QueuePanel(
    child: Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      mainAxisSize: MainAxisSize.min,
      children: [
        Padding(
          padding: const EdgeInsets.only(left: 16, right: 4),
          child: Row(
            children: [
              Expanded(
                child: Text(
                  _held ? '${widget.label} · 旧片段' : widget.label,
                  style: Theme.of(context).textTheme.bodySmall,
                ),
              ),
              IconButton(
                tooltip: '查看最新',
                onPressed: () {
                  setState(() => _shown = widget.text);
                  _jump();
                },
                icon: const Icon(Icons.vertical_align_bottom),
              ),
              IconButton(
                tooltip: '复制日志',
                onPressed: () =>
                    Clipboard.setData(ClipboardData(text: widget.text)),
                icon: const Icon(Icons.copy_outlined),
              ),
            ],
          ),
        ),
        const Divider(),
        SizedBox(
          height: 300,
          child: Scrollbar(
            controller: _scroll,
            child: SingleChildScrollView(
              controller: _scroll,
              padding: const EdgeInsets.all(16),
              child: SingleChildScrollView(
                scrollDirection: Axis.horizontal,
                child: SelectableText(_shown, style: queueMonospace),
              ),
            ),
          ),
        ),
      ],
    ),
  );
}

/// Expanded by default. Collapsing never hides the settings or other tools.
class QueueSidebar extends StatefulWidget {
  const QueueSidebar({
    super.key,
    required this.selected,
    required this.onSelect,
    required this.onSettings,
    required this.onMore,
    this.settingsOpen = false,
  });
  final int selected;
  final ValueChanged<int> onSelect;
  final VoidCallback onSettings, onMore;
  final bool settingsOpen;
  @override
  State<QueueSidebar> createState() => _QueueSidebarState();
}

class _QueueSidebarState extends State<QueueSidebar> {
  bool _collapsed = false;
  @override
  Widget build(BuildContext context) {
    final colors = Theme.of(context).colorScheme;
    Widget item(String label, IconData icon, bool selected, VoidCallback tap) =>
        Tooltip(
          message: label,
          child: Padding(
            padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 3),
            child: Material(
              color: selected ? colors.surfaceContainerLow : Colors.transparent,
              borderRadius: BorderRadius.circular(7),
              child: ListTile(
                minTileHeight: 38,
                minLeadingWidth: 18,
                horizontalTitleGap: 12,
                contentPadding: EdgeInsets.symmetric(
                  horizontal: _collapsed ? 5 : 12,
                ),
                leading: Icon(
                  icon,
                  size: 18,
                  color: selected ? colors.onSurface : colors.onSurfaceVariant,
                ),
                title: _collapsed
                    ? null
                    : Text(label, style: const TextStyle(fontSize: 14)),
                selected: selected,
                onTap: tap,
              ),
            ),
          ),
        );
    return Container(
      width: _collapsed ? 64 : 208,
      decoration: BoxDecoration(
        color: colors.surfaceContainerLowest,
        border: Border(right: BorderSide(color: colors.outlineVariant)),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          const SizedBox(height: 24),
          Padding(
            padding: EdgeInsets.symmetric(horizontal: _collapsed ? 7 : 16),
            child: Row(
              children: [
                if (!_collapsed)
                  Expanded(
                    child: FittedBox(
                      fit: BoxFit.scaleDown,
                      alignment: Alignment.centerLeft,
                      child: Text(
                        'Inspire Queue',
                        style: const TextStyle(
                          fontFamily: 'Georgia',
                          fontSize: 22,
                        ),
                      ),
                    ),
                  ),
                IconButton(
                  tooltip: _collapsed ? '展开侧栏' : '收起侧栏',
                  onPressed: () => setState(() => _collapsed = !_collapsed),
                  icon: const Icon(Icons.view_sidebar_outlined),
                ),
              ],
            ),
          ),
          if (!_collapsed)
            Padding(
              padding: const EdgeInsets.fromLTRB(24, 0, 12, 24),
              child: Text(
                '个人计算工作台',
                style: Theme.of(context).textTheme.bodySmall,
              ),
            ),
          Expanded(
            child: ListView(
              children: [
                item(
                  '总览',
                  Icons.grid_view_outlined,
                  !widget.settingsOpen && widget.selected == 0,
                  () => widget.onSelect(0),
                ),
                item(
                  'GPU 任务',
                  Icons.article_outlined,
                  !widget.settingsOpen && widget.selected == 1,
                  () => widget.onSelect(1),
                ),
                item(
                  '服务器',
                  Icons.dns_outlined,
                  !widget.settingsOpen && widget.selected == 2,
                  () => widget.onSelect(2),
                ),
                item(
                  '终端',
                  Icons.terminal_outlined,
                  !widget.settingsOpen && widget.selected == 3,
                  () => widget.onSelect(3),
                ),
                item(
                  '文件',
                  Icons.folder_open,
                  !widget.settingsOpen && widget.selected == 4,
                  () => widget.onSelect(4),
                ),
                item(
                  '飞书任务',
                  Icons.task_alt,
                  !widget.settingsOpen && widget.selected == 5,
                  () => widget.onSelect(5),
                ),
                Tooltip(
                  message: '分屏工作区与其他工具',
                  child: item(
                    '更多工具',
                    Icons.more_horiz,
                    !widget.settingsOpen && widget.selected > 5,
                    widget.onMore,
                  ),
                ),
              ],
            ),
          ),
          const Padding(
            padding: EdgeInsets.symmetric(horizontal: 24),
            child: Divider(),
          ),
          item(
            '设置',
            Icons.settings_outlined,
            widget.settingsOpen,
            widget.onSettings,
          ),
          const SizedBox(height: 12),
        ],
      ),
    );
  }
}
